"""T2: bộ chiếu phản hồi (outbox của reaction), theo thiết kế mục 3.5.

Chạy: python tests/run.py feedback_projector -v

Dùng kho thật trên SQLite tạm (conversations.db, team.sqlite3, resonance.sqlite3) và không có
engine nào, vì bộ chiếu chỉ là code. Các ca được kiểm:
- chiếu lặp lại không sinh thêm gì (idempotent theo source_ref);
- thứ tự theo mã nhật ký, chỉ áp trạng thái ròng (các dòng cũ thành superseded); bỏ hết thì gỡ
  nguồn;
- bộ chiếu lỗi thì chiếu lại ở nhịp sau và lúc khởi động; kho lỗi không làm mất reaction và không
  tác động hai lần;
- trạng thái hiển thị được ghi ngược theo lý do; reaction do agent bấm không tạo lý do.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import itertools
import os
import threading
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-fb-proj-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
SCRATCH = Path(mkdtemp(prefix='naota-fb-proj-w-'))

import agent_ledger  # noqa: E402
import feedback_projector  # noqa: E402
import sessions  # noqa: E402
import team_store  # noqa: E402
from resonance_store import GoalStore, Principal  # noqa: E402

Projector = feedback_projector.FeedbackProjector
WakeReasons = agent_ledger.WakeReasons
failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{detail}")
    if not cond:
        failures.append(name)


_world_numbers = itertools.count(1)


def world(label):
    """A fresh folder with its own goal, session and team stores, one enabled agent ("viet") and its
    private chat. `w.resonance_down = True` makes the projector's resonance lookup raise."""
    folder = SCRATCH / f'{next(_world_numbers):02d}-{label}'
    folder.mkdir()
    w = SimpleNamespace(folder=folder, resonance_down=False)
    w.goals = GoalStore(folder / 'resonance.sqlite3')
    w.chats = sessions.SessionStore(db_path=folder / 'chat.db')
    w.teams = team_store.TeamStore(folder / 'team.sqlite3')
    w.agent = w.goals.agent_set_enabled(Principal('owner', 'owner', str(folder)), 'viet', True)
    w.key = w.agent['agent_key']
    w.sid = w.chats.create_session(brain=str(folder), channel='agent:viet')

    def resonance():
        if w.resonance_down:
            raise RuntimeError('kho resonance đang khoá')
        return w.goals

    w.projector = Projector(resonance=resonance, sessions=lambda: w.chats, teams=lambda: w.teams)
    w.wake = WakeReasons(w.goals)
    return w


def react(w, mid, nonce, value='like', sid=None, **extra):
    return w.chats.set_dm_reaction(
        sid or w.sid, mid, value=value, nonce=nonce, agent_key=w.key, **extra
    )


def effect(w, log_id):
    return w.chats.dm_reaction_log_row(log_id)['effect_state']


def ref(log_id):
    return f'rx:dm:{log_id}'


# Chiếu lặp lại không sinh thêm gì.
w = world('idem')
mid = w.chats.append_message(w.sid, 'assistant', 'Bài viết số một')
first = react(w, mid, 'n1', 'love')
frames = w.projector.project('dm', first['log_id'])
frames_again = w.projector.project('dm', first['log_id'])
reasons = w.wake.reasons(agent_key=w.key)
check(
    'chiếu: một lý do reaction_review ở ngữ cảnh dm:<agent_key>',
    len(reasons) == 1
    and (reasons[0]['context_ref'], reasons[0]['code']) == (f'dm:{w.key}', 'reaction_review'),
    reasons,
)
check(
    'chiếu lại cùng dòng: không thêm nguồn, không thêm lý do',
    len(w.wake.sources(reasons[0]['id'])) == 1 and frames_again == [],
)
row = w.chats.dm_reaction_log_row(first['log_id'])
check(
    'dòng nhật ký done kèm bằng chứng tác động',
    row['effect_state'] == 'done'
    and row['effect_refs'].get('route') == 'l3'
    and row['effect_refs'].get('source_ref') == ref(first['log_id']),
    row,
)
check(
    'trạng thái reaction: Chờ xem xét',
    w.chats.dm_reaction_of(w.sid, mid)['status'] == 'pending_review',
)
check(
    'gói WS chat_reaction mang trạng thái mới',
    frames
    and frames[0]['type'] == 'chat_reaction'
    and frames[0]['reaction']['status'] == 'pending_review',
    frames,
)

# Thứ tự, và chỉ áp trạng thái ròng.
w = world('order')
mid = w.chats.append_message(w.sid, 'assistant', 'Bài hai')
logs = [react(w, mid, f'o{n}', value)['log_id'] for n, value in enumerate(('like', 'sad', 'angry'))]
w.projector.project_pending()
states = [effect(w, log_id) for log_id in logs]
check(
    'ba lần đổi chưa chiếu: chỉ áp trạng thái ròng của dòng mới nhất, dòng cũ superseded',
    states == ['superseded', 'superseded', 'done'],
    states,
)
reasons = w.wake.reasons(agent_key=w.key)
check(
    'một lý do, đúng một nguồn (dòng mới nhất)',
    len(reasons) == 1
    and [src['source_ref'] for src in w.wake.sources(reasons[0]['id'])] == [ref(logs[-1])],
    [w.wake.sources(reason['id']) for reason in reasons],
)
# Đổi sau khi đã chiếu: nguồn cũ rời khỏi lý do đang chờ.
fourth = react(w, mid, 'o4', 'wow')['log_id']
w.projector.project('dm', fourth)
live = [src['source_ref'] for src in w.wake.sources(reasons[0]['id'], live_only=True)]
check(
    'đổi reaction: nguồn cũ gỡ khỏi lý do còn chờ, nguồn mới vào cùng lý do',
    live == [ref(fourth)] and w.wake.source(ref(logs[-1]))['removed_at'] is not None,
    live,
)
cleared = react(w, mid, 'o5', None)['log_id']
w.projector.project('dm', cleared)
check(
    'bỏ hết: nguồn gỡ, lý do không còn nguồn thì superseded, reaction null',
    w.wake.get(reasons[0]['id'])['status'] == 'superseded'
    and w.chats.dm_reaction_of(w.sid, mid) is None
    and w.chats.dm_reaction_log_row(cleared)['effect_refs']['route'] == 'cleared',
)

# Bộ chiếu lỗi: chiếu lại ở nhịp sau và lúc khởi động.
w = world('retry')
mid = w.chats.append_message(w.sid, 'assistant', 'Bài ba')
w.resonance_down = True
held = react(w, mid, 'r1', 'haha')
check(
    'lỗi kho resonance: project không ném, reaction vẫn lưu, dòng giữ pending',
    w.projector.project('dm', held['log_id']) == []
    and w.chats.dm_reaction_of(w.sid, mid)['value'] == 'haha'
    and effect(w, held['log_id']) == 'pending',
)
w.projector.project_pending()
check('nhịp lúc kho còn lỗi: vẫn pending, không ném', effect(w, held['log_id']) == 'pending')
w.resonance_down = False
w.projector.project_pending()
check(
    'nhịp sau khi kho hết lỗi: chiếu xong, đúng một lý do',
    effect(w, held['log_id']) == 'done' and len(w.wake.reasons(agent_key=w.key)) == 1,
)
# Khởi động lại: một bộ chiếu mới trên các kho vừa mở lại.
mid2 = w.chats.append_message(w.sid, 'assistant', 'Bài bốn')
w.resonance_down = True
later = react(w, mid2, 'r2', 'sad')
w.projector.project('dm', later['log_id'])
chats2 = sessions.SessionStore(db_path=w.chats.db_path)
goals2 = GoalStore(w.goals.path)
restarted = Projector(resonance=lambda: goals2, sessions=lambda: chats2, teams=lambda: None)
restarted.project_pending()
wake2 = WakeReasons(goals2)
pending = wake2.reasons(agent_key=w.key, status='pending')
check(
    'khởi động lại: dòng còn pending được chiếu, gom vào lý do đang chờ (không tác động kép)',
    chats2.dm_reaction_log_row(later['log_id'])['effect_state'] == 'done'
    and len(pending) == 1
    and len(wake2.sources(pending[0]['id'])) == 2,
)
restarted.project_pending()
check(
    'chiếu lại lần nữa: không đổi gì',
    len(wake2.sources(wake2.reasons(agent_key=w.key)[0]['id'])) == 2,
)


class DiesBeforeDone(Projector):
    """Fails once, right between the two stores: after the source is gathered, before "done"."""

    boom = True

    def _mark(self, kind, ids, state, refs=None):
        if self.boom and state == 'done':
            self.boom = False
            raise RuntimeError('chết giữa hai kho')
        return super()._mark(kind, ids, state, refs)


# Lỗi giữa chừng (đã gom nguồn nhưng chưa đánh done): chiếu lại không gom thêm lần nữa.
w = world('half')
flaky = DiesBeforeDone(resonance=lambda: w.goals, sessions=lambda: w.chats, teams=lambda: w.teams)
mid = w.chats.append_message(w.sid, 'assistant', 'Bài năm')
half = react(w, mid, 'h1', 'love')
flaky.project('dm', half['log_id'])
check(
    'chết giữa hai kho: nguồn đã gom nhưng dòng còn pending',
    effect(w, half['log_id']) == 'pending' and w.wake.source(ref(half['log_id'])) is not None,
)
flaky.project_pending()
check(
    'chiếu lại: done, vẫn đúng một nguồn một lý do (idempotent theo source_ref)',
    effect(w, half['log_id']) == 'done'
    and len(w.wake.reasons(agent_key=w.key)) == 1
    and len(w.wake.sources(w.wake.reasons()[0]['id'])) == 1,
)

# Trạng thái hiển thị được ghi ngược theo lý do.
reason_id = w.wake.reasons(agent_key=w.key)[0]['id']
w.wake.claim(reason_id, try_busy=lambda: True)
frames = flaky.refresh('dm', [half['log_id']])
check(
    "lý do đang chạy: reaction 'Đang xem xét', có gói WS",
    w.chats.dm_reaction_of(w.sid, mid)['status'] == 'reviewing'
    and frames
    and frames[0]['reaction']['status'] == 'reviewing',
    frames,
)
w.wake.settle(reason_id, 'ok', consumed=[ref(half['log_id'])])
flaky.project_pending()
check(
    "lý do phục vụ xong và đã tiêu thụ nguồn: 'Không cần đổi'",
    w.chats.dm_reaction_of(w.sid, mid)['status'] == 'no_change',
)
w.chats.set_dm_reaction_status(
    w.sid, mid, 'owner', half['log_id'], 'adjusted', 'Đã sửa cách trình bày'
)
flaky.project_pending()
check(
    'trạng thái do lượt xem xét thật ghi (adjusted) không bị bộ chiếu ghi đè',
    w.chats.dm_reaction_of(w.sid, mid)['status'] == 'adjusted',
)

# Trong nhóm: reaction do agent bấm không tạo lý do; trang chính không gắn agent nào.
w = world('team')
team_id = team_store.new_team_id()
team_sid = w.chats.create_session(brain=str(w.folder), channel=f'team:{team_id}')
w.teams.create_team(str(w.folder), 'Đội', '', team_sid, team_id=team_id)
team_msg, _ = w.chats.append_team_message(
    team_sid, 'assistant', 'Tin của Viết', author_kind='agent', author_ref=w.key
)
TEAM_TARGET = dict(
    team_id=team_id,
    session_id=team_sid,
    message_id=team_msg,
    agent_key=w.key,
    task_id=None,
    content_sha='s',
)
by_agent = w.teams.set_reaction_ex(
    **TEAM_TARGET, value='like', nonce='ta1', reactor='agent:ag_khac', source_kind='member'
)
w.projector.project('team', by_agent['log_id'])
check(
    "reaction của agent (member): không tạo lý do, trạng thái 'Đã nhận'",
    w.wake.reasons() == []
    and w.teams.reaction_of(team_sid, team_msg, 'agent:ag_khac')['status'] == 'received'
    and w.teams.reaction_log_row(by_agent['log_id'])['effect_refs']['route'] == 'agent_reaction',
)
by_owner = w.teams.set_reaction_ex(**TEAM_TARGET, value='love', nonce='to1')
w.projector.project('team', by_owner['log_id'])
reasons = w.wake.reasons()
check(
    'reaction của chủ trong nhóm: lý do ở ngữ cảnh team:<id>',
    len(reasons) == 1
    and reasons[0]['context_ref'] == f'team:{team_id}'
    and w.teams.reaction_of(team_sid, team_msg)['status'] == 'pending_review',
    reasons,
)
main_sid = w.chats.create_session(brain=str(w.folder))
naota_msg = w.chats.append_message(main_sid, 'assistant', 'Câu của Naota')
plain = w.chats.set_dm_reaction(main_sid, naota_msg, value='like', nonce='mn1')
w.projector.project('dm', plain['log_id'])
check(
    "trang Trò chuyện chính (không agent): 'Đã nhận', không lý do",
    w.chats.dm_reaction_of(main_sid, naota_msg)['status'] == 'received'
    and len(w.wake.reasons()) == 1,
)
check(
    'dòng nhật ký cũ của nhóm (trước T2) coi như đã chiếu: mặc định effect_state done',
    "DEFAULT 'done'" in str(team_store._T2_REACTION_COLS),
)

# Review T2 P3: hai lần chiếu đua nhau trên cùng một cặp (route với nhịp, hoặc hai lần đổi liền).
w = world('race')
mid = w.chats.append_message(w.sid, 'assistant', 'Tin bị đổi nhanh hai lần')
older = react(w, mid, 'race-1', 'love')
real_pair = w.projector._pair
old_read_pair, new_projected = threading.Event(), threading.Event()
newer = {}


def pair_then_pause(kind, row):
    pair = real_pair(kind, row)
    if int(row['id']) == int(older['log_id']) and not old_read_pair.is_set():
        old_read_pair.set()
        # The older projection has read the pair; inside this gap the newer row is written and
        # projected.
        new_projected.wait(0.6)
    return pair


def write_and_project_newer():
    old_read_pair.wait(5)
    newer['row'] = react(w, mid, 'race-2', 'angry')
    w.projector.project('dm', newer['row']['log_id'])
    new_projected.set()


w.projector._pair = pair_then_pause
racers = [
    threading.Thread(target=lambda: w.projector.project('dm', older['log_id'])),
    threading.Thread(target=write_and_project_newer),
]
for racer in racers:
    racer.start()
for racer in racers:
    racer.join(10)
w.projector._pair = real_pair
live = [
    src['source_ref']
    for reason in w.wake.reasons(agent_key=w.key)
    for src in w.wake.sources(reason['id'])
    if src.get('removed_at') is None
]
check(
    'review T2 P3: chiếu chạy đua: chỉ còn nguồn của trạng thái mới nhất, nguồn cũ không sống lại',
    live == [ref(newer['row']['log_id'])],
    live,
)

# Review T2 vòng 2: dọn bảng khoá cặp không bao giờ bỏ một khoá đang bị giữ hay đang có người chờ.
with feedback_projector._pair_lock('cap:giu'):
    for k in range(5200):
        with feedback_projector._pair_lock(f'cap:{k}'):
            pass
    locks = feedback_projector._LOCKS
    check(
        'review T2 vòng 2: khoá cặp đang giữ không bị dọn khi bảng khoá đầy',
        'cap:giu' in locks and locks['cap:giu'][1] == 1 and len(locks) <= 5001 + 2500,
        len(locks),
    )

print(f"\n{'FAIL' if failures else 'PASS'} - test_feedback_projector: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
