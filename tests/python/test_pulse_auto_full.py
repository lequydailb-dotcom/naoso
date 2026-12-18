"""Full-permission Auto (2026-11-14): self-wake turns with tools, self-set
follow-up times, suggestions and reminders.

    python tests/run.py pulse_auto_full -v

The repo owner, 14/11/2026: switching Auto on means accepting full permission,
action included; the agent "scans the tools, sets its own reminders and looks for
what is useful"; its messages are "suggestions and reminders", short and plain.
Real store (resonance.sqlite3), FAKE clock, FAKE engine. No real model:
- contexts with tool turns: scan on EVERY wake (no waiting for 3 wakes, no once-a-day cap), ask for `tool_turn`,
  carry the SELF-WAKE instructions and the host's context block; other contexts keep the text-only turn as in T3;
- self-set follow-ups: stored in the owner's time zone, clamped, de-duplicated, capped; when due they get a wake of their
  own, act as that wake's opportunity and close once the turn finishes; a failed turn does not refire every tick; only
  the owning context can cancel them;
- work already done (`did`) is always reported, bypassing the judge; messages with no work still go through the judge;
  the message kind travels along;
- the notification router's "Assistant suggestions" group defaults to ringing from the notable level, other groups keep
  the old default."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pulse-auto-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORLDS_DIR = Path(tempfile.mkdtemp(prefix='naota-pulse-auto-w-'))

import agent_pulse as AP  # noqa: E402
import agent_pulse_host as H  # noqa: E402
import notify_policy  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []
DAY = 86400.0
START = 2_000_000_000.0
OWNER_TZ = timezone(timedelta(hours=7))


def expect(label, passed, note=''):
    detail = f'  {str(note)[:400]}' if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


def owner_time(ts):
    """A timestamp written the way the model writes times: owner-local, minute precision."""
    return datetime.fromtimestamp(ts, tz=OWNER_TZ).strftime('%Y-%m-%d %H:%M')


class FakeClock:
    def __init__(self, now):
        self.t = now

    def __call__(self):
        return self.t


class FakeEngine:
    """Records each request; the reply is fixed text or a function of the request."""

    def __init__(self, reply):
        self.text = reply
        self.calls = []
        self.fail = None

    def engine_for(self, key, ctx, purpose):
        async def run_turn(request):
            # A tool turn reports (provider, model) the way `_team_engine_for` does; a text-only
            # turn passes nothing.
            if request.get('tool_turn'):
                await request['engine_started']('fake', 'fake-model')
            else:
                await request['engine_started']()
            self.calls.append(request)
            if self.fail:
                raise self.fail
            reply = self.text(request) if callable(self.text) else self.text
            return {'text': reply, 'tokens_in': 3, 'tokens_out': 4}

        return 'fake', 'fake-model', run_turn


class FakeJudge:
    def __init__(self, verdict='speak'):
        self.verdict = verdict
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return {'verdict': self.verdict, 'reason': 'test', 'decision_id': 5}


world_count = [0]


def make_world(
    reply='{"action": "none"}',
    tools=lambda key, ctx: ctx.startswith('dm:'),
    ctx_text='## Giờ hiện tại\nX',
    judge=None,
):
    """A fresh store with one enabled agent, its fakes, and a PulseHost wired to them."""
    world_count[0] += 1
    brain_dir = WORLDS_DIR / f'{world_count[0]:02d}'
    brain_dir.mkdir()
    store = RS.GoalStore(brain_dir / 'resonance.sqlite3')
    owner = RS.Principal('owner', 'owner', str(brain_dir))
    agent = store.agent_set_enabled(owner, 'a0', True)['agent_key']
    AP.set_state(store, agent, '*', 'on', at=START)
    clock = FakeClock(START)
    engine = FakeEngine(reply)
    box = {'busy': set(), 'sent': [], 'contexts': {}}

    def scan_context(key, ctx, now):
        if isinstance(ctx_text, Exception):
            raise ctx_text
        return ctx_text

    def send(key, ctx, text, meta):
        box['sent'].append((key, ctx, text, dict(meta)))
        return {'session_id': 's1', 'message_id': 70 + len(box['sent'])}

    deps = H.PulseHostDeps(
        store=lambda: store,
        agents=lambda: [{'agent_key': agent, 'brain_id': str(brain_dir)}],
        contexts=lambda key: box['contexts'].get(key, [f'dm:{key}']),
        busy=lambda key: key in box['busy'],
        try_busy=lambda key, tok: key not in box['busy'],
        release_busy=lambda key, tok: None,
        opportunities=lambda key, ctx, iv: [],
        persona=lambda key: 'Bạn là trợ lý.',
        engine_for=engine.engine_for,
        can_enqueue=lambda key, ctx: False,
        propose=lambda key, ctx, item, src: 'msg:9',
        send=send,
        interacted=lambda p: False,
        clock=clock,
        spawn=asyncio.ensure_future,
        tool_scan=tools,
        scan_context=scan_context,
        tz=lambda: OWNER_TZ,
    )
    judge = judge or FakeJudge()
    host = H.PulseHost(deps, judge=judge, budget=lambda key, purpose, at=None: (True, ''))
    return SimpleNamespace(
        store=store,
        agent=agent,
        ctx=f'dm:{agent}',
        clock=clock,
        engine=engine,
        box=box,
        host=host,
        judge=judge,
    )


def set_due(store, key, ctx, when):
    with store._Tx(store) as conn:
        conn.execute(
            'UPDATE agent_pulse SET next_due_at=? WHERE agent_key=? AND context_ref=?',
            (when, key, ctx),
        )


def tick(w):
    async def tick_and_settle():
        await w.host.tick()
        await w.host.wait_idle()

    asyncio.run(tick_and_settle())


def wake_once(w, ctx=None):
    """Register the context and let a day pass so its first wake is due, then tick."""
    AP.ensure_row(w.store, w.agent, ctx or w.ctx, at=START)
    w.clock.t = START + DAY + 1
    tick(w)


def followups(w, status=None, ctx=None):
    query = 'SELECT * FROM pulse_followups WHERE agent_key=? AND context_ref=?'
    args = [w.agent, ctx or w.ctx]
    if status:
        query += ' AND status=?'
        args.append(status)
    with closing(w.store._conn()) as conn:
        return [dict(r) for r in conn.execute(query + ' ORDER BY id', args).fetchall()]


def add_followups(w, items, **options):
    return AP.add_followups(w.store, w.agent, w.ctx, items, **options)


# ===== Tool turns: scan on every wake, with full instructions and context =====
w = make_world()
wake_once(w)
expect(
    'chat riêng, Auto bật: lần thức đầu đã quét (không đợi 3 lần thức)',
    len(w.engine.calls) == 1,
    len(w.engine.calls),
)
request = w.engine.calls[0] if w.engine.calls else {}
system_prompt = request.get('system', '')
expect('lượt quét xin công cụ (tool_turn)', request.get('tool_turn') is True, request)
expect(
    'hướng dẫn LẦN TỰ THỨC: toàn quyền, tự hẹn mốc, ngưỡng nhắn cao, gợi ý và nhắc nhở',
    all(part in system_prompt for part in ('LẦN TỰ THỨC', 'toàn quyền', 'follow_ups', 'reminder')),
    system_prompt[-600:],
)
expect(
    'khối ngữ cảnh của host vào lời nhắc, kèm lý do thức',
    '## Giờ hiện tại' in request.get('prompt', '')
    and 'Lý do thức lần này' in request.get('prompt', ''),
    request.get('prompt'),
)
expect(
    'hướng dẫn không có ký tự gạch ngang dài',
    '\u2014' not in H.TOOL_SCAN_RULES and '\u2013' not in H.TOOL_SCAN_RULES,
)
w.clock.t += DAY + 1
set_due(w.store, w.agent, w.ctx, w.clock.t - 1)
tick(w)
expect(
    'lần thức kế tiếp trong ngày vẫn quét (không còn trần một lần mỗi ngày)',
    len(w.engine.calls) == 2,
    len(w.engine.calls),
)
import agent_ledger  # noqa: E402

expect(
    'sổ lượt: mỗi lượt có công cụ ghi engine thật đã báo',
    all(row['engine'] == 'fake' for row in agent_ledger.CallLedger(w.store).rows()),
    '',
)

# The context block fails: the tool scan still runs.
w = make_world(ctx_text=RuntimeError('hỏng'))
wake_once(w)
expect(
    'khối ngữ cảnh lỗi: lượt vẫn chạy, lời nhắc vẫn có lý do thức',
    len(w.engine.calls) == 1 and 'Lý do thức lần này' in w.engine.calls[0]['prompt'],
    w.engine.calls,
)

# A team context keeps the text-only turn, with the limited T3 scan rules.
w = make_world()
w.box['contexts'][w.agent] = ['team:tA']
wake_once(w, ctx='team:tA')
expect(
    'ngữ cảnh nhóm: không có cơ hội thì lần thức đầu không gọi model (lượt chỉ chữ như T3)',
    w.engine.calls == [],
    w.engine.calls,
)
w = make_world(tools=lambda key, ctx: False)
wake_once(w)
expect(
    'tắt lượt có công cụ (NAOTA_PULSE_TOOLS=0): chat riêng về lượt chỉ chữ như T3',
    w.engine.calls == [],
    w.engine.calls,
)

# ===== Self-set follow-ups =====
w = make_world()
first_batch = add_followups(
    w,
    [
        {'at': owner_time(START + 5 * 3600), 'note': 'Kiểm bãi gửi xe trước giải chạy'},
        {'at': owner_time(START + 60), 'note': 'Quá sớm thì kẹp 10 phút'},
        {'at': owner_time(START + 90 * DAY), 'note': 'Quá xa'},
        {'at': 'không phải giờ', 'note': 'Sai dạng'},
    ],
    tz=OWNER_TZ,
    by='call:1',
    at=START,
)
expect(
    'mốc theo múi giờ của chủ: 19:00 giờ VN đúng epoch',
    abs(first_batch['added'][0]['due_at'] - (START + 5 * 3600)) < 60,
    first_batch,
)
expect(
    'mốc quá sớm bị kẹp về 10 phút',
    abs(first_batch['added'][1]['due_at'] - (START + AP.FOLLOWUP_MIN_S)) < 1,
    first_batch,
)
expect(
    'mốc quá xa và sai dạng bị bỏ có lý do',
    first_batch['dropped'] == ['too_far', 'bad_time'],
    first_batch,
)
duplicate = add_followups(
    w,
    [{'at': owner_time(START + 5 * 3600 + 600), 'note': 'Kiểm bãi gửi xe trước giải chạy'}],
    tz=OWNER_TZ,
    at=START,
)
expect(
    'mốc trùng (cùng ghi chú, cách dưới 30 phút) bị bỏ',
    duplicate['added'] == [] and duplicate['dropped'] == ['duplicate'],
    duplicate,
)
over_scan_cap = add_followups(
    w, [{'at': START + (i + 2) * 3600, 'note': f'm{i}'} for i in range(5)], at=START
)
expect(
    'một lượt hẹn tối đa 3 mốc',
    len(over_scan_cap['added']) == 3 and over_scan_cap['dropped'] == ['per_scan', 'per_scan'],
    over_scan_cap,
)
fill_to_cap = add_followups(
    w, [{'at': START + (i + 20) * 3600, 'note': f'n{i}'} for i in range(3)], at=START
)
expect(
    'mỗi ngữ cảnh giữ tối đa 8 mốc đang chờ',
    len(fill_to_cap['added']) == 3 and len(followups(w, 'pending')) == AP.FOLLOWUP_MAX_PENDING,
    fill_to_cap,
)
other_agent = w.store.agent_set_enabled(RS.Principal('owner', 'owner', 'x'), 'a9', True)[
    'agent_key'
]
earliest_id = followups(w, 'pending')[0]['id']
expect(
    'huỷ mốc của ngữ cảnh khác: không có tác dụng',
    AP.cancel_followups(w.store, other_agent, f'dm:{other_agent}', [earliest_id], at=START) == 0,
)
listed = AP.view(w.store, w.agent).get('followups') or []
expect(
    'khung bảng Nhịp có mốc đang chờ (giờ, ghi chú, ngữ cảnh), xếp theo giờ',
    len(listed) == AP.FOLLOWUP_MAX_PENDING
    and listed[0]['context_ref'] == w.ctx
    and listed == sorted(listed, key=lambda f: f['due_at']),
    listed[:2],
)
expect(
    'huỷ mốc của chính mình',
    AP.cancel_followups(w.store, w.agent, w.ctx, [earliest_id, 'x'], at=START) == 1
    and followups(w)[0]['status'] == 'cancelled',
)

# A scan sets a follow-up; when due it gets its own wake, is that wake's opportunity, and closes
# once the turn finishes.
BIB_DUE = START + DAY + 3 * 3600
scan_count = {'n': 0}


def first_scan_sets_followup(request):
    scan_count['n'] += 1
    if scan_count['n'] == 1:
        return (
            'Đã xem lịch.\n```json\n{"action": "none", "follow_ups": [{"at": "'
            + owner_time(BIB_DUE)
            + '", "note": "Kiểm lại lịch lấy BIB"}]}\n```'
        )
    return '{"action": "none"}'


w = make_world(reply=first_scan_sets_followup)
wake_once(w)
pending = followups(w, 'pending')
expect(
    'lượt quét trả follow_ups: mốc được ghi (kể cả khi action none)',
    len(pending) == 1
    and pending[0]['note'] == 'Kiểm lại lịch lấy BIB'
    and abs(pending[0]['due_at'] - BIB_DUE) < 60,
    pending,
)
scan_event = AP.events(w.store, w.agent, w.ctx, kinds=('scan',))[0]
expect(
    'sự kiện quét ghi mốc đã hẹn',
    (scan_event['payload']['result'].get('followups') or {}).get('added'),
    scan_event,
)
pulse_row = AP.row(w.store, w.agent, w.ctx)
expect(
    'lịch theo bậc vẫn ở 1 ngày sau (mốc không đổi bậc)',
    pulse_row['next_due_at'] > START + 2 * DAY - 10,
    pulse_row,
)
w.clock.t = BIB_DUE + 5
tick(w)
expect(
    'tới mốc: một lần thức riêng, không đợi lịch theo bậc',
    len(w.engine.calls) == 2,
    len(w.engine.calls),
)
last_prompt = w.engine.calls[-1]['prompt']
expect(
    'mốc là lý do của lần thức đó',
    'followup:' in last_prompt and 'Kiểm lại lịch lấy BIB' in last_prompt,
    last_prompt[-300:],
)
expect('mốc đóng khi lượt quét chạy xong', followups(w)[0]['status'] == 'done', followups(w))
w.clock.t += 60
tick(w)
expect('mốc đã đóng không kích hoạt lại', len(w.engine.calls) == 2, len(w.engine.calls))

# A failed turn: a fired follow-up is not retried every tick; it waits for the tiered wake.
w = make_world()
AP.ensure_row(w.store, w.agent, w.ctx, at=START)
add_followups(w, [{'at': START + 3600, 'note': 'Xem email BTC'}], at=START)
w.engine.fail = RuntimeError('engine hỏng')
w.clock.t = START + 3600 + 5
tick(w)
expect('mốc tới giờ: thức và gọi engine', len(w.engine.calls) == 1, len(w.engine.calls))
for _ in range(3):
    w.clock.t += 30
    tick(w)
expect('lượt lỗi: mốc không kích hoạt lại mỗi nhịp', len(w.engine.calls) == 1, len(w.engine.calls))
pending = followups(w)
expect(
    'lượt lỗi: mốc vẫn chờ (đã đánh dấu kích hoạt)',
    pending[0]['status'] == 'pending' and pending[0]['fired_at'],
    pending,
)
w.engine.fail = None
w.clock.t = AP.row(w.store, w.agent, w.ctx)['next_due_at'] + 1
tick(w)
expect(
    'lần thức theo bậc kế tiếp: mốc còn chờ vẫn là lý do, rồi đóng',
    len(w.engine.calls) == 2
    and 'Xem email BTC' in w.engine.calls[-1]['prompt']
    and followups(w)[0]['status'] == 'done',
    w.engine.calls[-1:],
)

# Busy when the follow-up comes due: nothing is recorded, the next tick takes it.
w = make_world()
AP.ensure_row(w.store, w.agent, w.ctx, at=START)
add_followups(w, [{'at': START + 3600, 'note': 'x'}], at=START)
w.box['busy'].add(w.agent)
w.clock.t = START + 3600 + 5
tick(w)
expect(
    'bận lúc mốc tới giờ: không thức',
    w.engine.calls == [] and followups(w)[0]['fired_at'] is None,
)
w.box['busy'].clear()
w.clock.t += 30
tick(w)
expect('hết bận: nhịp sau thức theo mốc', len(w.engine.calls) == 1, len(w.engine.calls))

# Paused: follow-ups do not fire.
w = make_world()
AP.ensure_row(w.store, w.agent, w.ctx, at=START)
add_followups(w, [{'at': START + 3600, 'note': 'x'}], at=START)
AP.set_state(w.store, w.agent, w.ctx, 'paused', at=START)
w.clock.t = START + 3600 + 5
tick(w)
expect('tạm dừng: mốc tới giờ không đánh thức', w.engine.calls == [], w.engine.calls)

# A scan cancels its own follow-up.
w = make_world()
AP.ensure_row(w.store, w.agent, w.ctx, at=START)
stale_id = add_followups(w, [{'at': START + 5 * DAY, 'note': 'Hết ý nghĩa'}], at=START)['added'][0][
    'id'
]
w.engine.text = '{"action": "none", "cancel_follow_ups": [%d]}' % stale_id
w.clock.t = START + DAY + 1
tick(w)
expect(
    'lượt quét huỷ mốc qua cancel_follow_ups',
    followups(w)[0]['status'] == 'cancelled',
    followups(w),
)

# ===== Messages: suggestions and reminders; work done is always reported =====
w = make_world(
    reply='{"action": "say", "kind": "reminder", "text": "Anh ơi, mai 5h45 xuất phát.", '
    '"did": ["Thêm lịch lấy BIB"]}'
)
wake_once(w)
expect(
    'đã tự làm việc thật: tin gửi KHÔNG qua bộ phán xử',
    w.judge.calls == [] and len(w.box['sent']) == 1,
    w.box['sent'],
)
sent_meta = w.box['sent'][0][3] if w.box['sent'] else {}
expect(
    'tin mang loại nhắc nhở và danh sách việc đã làm',
    sent_meta.get('kind') == 'reminder' and sent_meta.get('did') == ['Thêm lịch lấy BIB'],
    sent_meta,
)
said = AP.events(w.store, w.agent, w.ctx, kinds=('said',))
expect(
    'sự kiện said ghi loại và việc đã làm',
    said and said[0]['payload'].get('kind') == 'reminder' and said[0]['payload'].get('did'),
    said,
)
with closing(w.store._conn()) as conn:
    proactive_count = conn.execute('SELECT COUNT(*) FROM pulse_proactive').fetchone()[0]
expect('tin đã gửi vào sổ tin chủ động (để học từ phản hồi)', proactive_count == 1)

w = make_world(reply='{"action": "none", "did": ["Trả lời email xác nhận phòng"]}')
wake_once(w)
expect(
    'đã làm mà chọn none: vẫn báo đúng việc đã làm',
    len(w.box['sent']) == 1
    and 'Trả lời email xác nhận phòng' in w.box['sent'][0][2]
    and w.judge.calls == [],
    w.box['sent'],
)

w = make_world(
    reply='{"action": "say", "kind": "suggestion", '
    '"text": "Anh xem điều khoản referral trước khi chạy ads."}',
    judge=FakeJudge('silent'),
)
wake_once(w)
expect(
    'tin không kèm việc đã làm: qua bộ phán xử, phán im thì không gửi',
    len(w.judge.calls) == 1 and w.box['sent'] == [],
    (w.judge.calls, w.box['sent']),
)
w.judge.verdict = 'speak'
w.clock.t += DAY + 1
set_due(w.store, w.agent, w.ctx, w.clock.t - 1)
tick(w)
expect(
    'phán nói: gửi, mang loại gợi ý',
    len(w.box['sent']) == 1
    and w.box['sent'][0][3].get('kind') == 'suggestion'
    and w.box['sent'][0][3].get('decision_id') == 5,
    w.box['sent'],
)

w = make_world(reply='{"action": "say", "kind": "lạ", "text": "Tin"}')
wake_once(w)
expect(
    'loại tin lạ thành gợi ý',
    w.box['sent'] and w.box['sent'][0][3].get('kind') == 'suggestion',
    w.box['sent'],
)

# ===== Reading the model output =====
WORDY_REPLY = (
    'Đã xem {email} và lịch.\n```json\n{"action": "say", "text": "a {b}", '
    '"follow_ups": [{"at": "2026-11-14 19:00"}]}\n```'
)
expect(
    'đọc khối JSON cuối khi trước đó có chữ và ngoặc nhọn',
    H.parse_action(WORDY_REPLY)
    == {'action': 'say', 'text': 'a {b}', 'follow_ups': [{'at': '2026-11-14 19:00'}]},
)
expect('không có JSON hợp lệ: None', H.parse_action('Không có gì {đáng} báo') is None)
expect(
    'parse_when: chuỗi không múi giờ theo tz, có múi giờ thì giữ',
    AP.parse_when('2026-11-14 19:00', OWNER_TZ)
    == datetime(2026, 11, 14, 19, 0, tzinfo=OWNER_TZ).timestamp()
    and AP.parse_when('2026-11-14T12:00+00:00', OWNER_TZ)
    == datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc).timestamp(),
)
expect(
    'say_kind: chỉ nhắc nhở khi nói rõ',
    [H.say_kind(kind) for kind in ('reminder', 'nhắc', '', None)]
    == ['reminder', 'reminder', 'suggestion', 'suggestion'],
)

# ===== Notification router: the suggestions group =====
notify_policy.STORE = Path(os.environ['NAOTA_STATE_DIR']) / 'notify_policy_test.json'
expect(
    'nhóm Gợi ý của trợ lý có trong danh sách nhóm',
    'suggest' in notify_policy.GROUPS
    and notify_policy.group_name('suggest') in ('Gợi ý của trợ lý', 'Assistant suggestions'),
)
expect(
    'nhóm gợi ý mặc định rung từ mức đáng chú ý',
    notify_policy.mode_of('suggest')['mode'] == 'important',
)


def verdict(group, level, text):
    return notify_policy.decide(group, level, text, record=False)['verdict']


expect('gợi ý mức đáng chú ý: rung', verdict('suggest', 'important', 'Gợi ý một') == 'loud')
expect(
    'nhóm khác giữ mặc định cũ: chỉ tin khẩn',
    notify_policy.mode_of('agent')['mode'] == notify_policy.DEFAULT_MODE == 'urgent'
    and verdict('agent', 'important', 'x') == 'quiet',
)
expect(
    'nhắc nhở của trợ lý (nhóm Nhắc lịch) là tin khẩn',
    notify_policy.level_of(group='reminder') == 'urgent',
)
notify_policy.set_mode('suggest', 'urgent')
expect(
    'chủ hạ nhóm gợi ý xuống chỉ tin khẩn: gợi ý thường không rung',
    verdict('suggest', 'important', 'Gợi ý hai') == 'quiet',
)

if failures:
    print(f'\n{len(failures)} FAIL')
    raise SystemExit(1)
print('\nTẤT CẢ OK')
