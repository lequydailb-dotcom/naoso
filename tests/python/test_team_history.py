"""Team chat T4, long history (spec sections 12.5 and 19; the functional half of case TC38).

    python tests/run.py team_history -v

Covers three things: the older part of a chat is summarised by plain code rather than a model;
searching a team ignores case and accents and never leaks another team's messages; opening a
team loads only its first page. Timing figures belong to tools/team_perf_bench.py, not here.
Everything runs on real stores in a temporary SQLite folder with a fake engine.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import unicodedata
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-hist-')
WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-team-hist-w-')) / 'w'

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


class FakeEngine:
    """Answers every request with a numbered result and keeps the requests for inspection."""

    def __init__(self):
        self.requests = []

    def engine_for(self, team, key, role):
        async def answer(request):
            self.requests.append(request)
            return {'text': f'Kết quả {len(self.requests)}'}

        return 'fake', 'fake', answer

    def last_prompt(self):
        return self.requests[-1]['prompt']


WORK_DIR.mkdir()
chat_store = sessions.SessionStore(db_path=WORK_DIR / 'chat.db')
task_db = task_store.TaskStore(WORK_DIR / 'kanban.sqlite3')
team_db = team_store.TeamStore(WORK_DIR / 'team.sqlite3')
engine = FakeEngine()
runner = TR.TeamRunner(
    teams=team_db,
    tasks=task_db,
    sessions=chat_store,
    engine_for=engine.engine_for,
    agent_info=lambda root, key: {'slug': key, 'name': key.title(), 'system': ''},
)


def new_team(name):
    """A team led by its single member `lan`, with a turn cap high enough never to bite."""
    team_id = team_store.new_team_id()
    session_id = chat_store.create_session(brain=str(WORK_DIR), channel=f'team:{team_id}')
    team_db.create_team(str(WORK_DIR), name, '', session_id, team_id=team_id)
    team_db.add_member(team_id, 'lan', 'lan')
    team_db.set_leader(team_id, 'lan')
    team_db.set_caps(team_id, {'daily_turns': 1000})
    return team_db.get(team_id)


def owner_says(team, text, msg_id):
    chat_store.append_team_message(
        team['session_id'], 'user', text, author_kind='owner', client_msg_id=msg_id
    )


def chat_turn(team, text, msg_id):
    asyncio.run(runner.run_replies(runner.submit(team['team_id'], text, client_msg_id=msg_id)))


def queue_job(team, text, msg_id):
    submitted = runner.submit(
        team['team_id'], text, mentions=['lan'], as_job=True, client_msg_id=msg_id
    )
    asyncio.run(runner.dispatch_once())
    return submitted['task_id']


def summary_block(prompt):
    return prompt.split('## Tóm tắt phần cũ')[1].split('\n## ')[0]


team_a = new_team('A')
team_b = new_team('B')

# Summary of the older part, built by code.
chat_turn(team_a, 'Câu đầu', 'c0')
check(
    'cửa sổ còn phủ hết phiên: không có khối tóm tắt',
    'Tóm tắt phần cũ' not in engine.last_prompt(),
)
for n in range(3):
    job_id = queue_job(team_a, f'Việc số {n}', f'j{n}')
    check(f'việc {n} xong', task_db.get_task(job_id)['status'] == 'done')
for n in range(40):
    owner_says(team_a, f'Tin đệm {n}', f'pad{n}')
queue_job(team_b, 'Việc NHÓM_B_BÍ_MẬT', 'b')
chat_turn(team_a, 'Tóm lại giúp', 'c1')
prompt = engine.last_prompt()
check(
    'lịch sử dài: có khối tóm tắt phần cũ do máy dựng, nói số tin cũ',
    'Tóm tắt phần cũ' in prompt
    and 'máy tự tóm, không phải model' in prompt
    and 'tin cũ hơn phần lịch sử' in prompt,
    prompt[-1500:],
)
check(
    'tóm tắt liệt kê việc đã xong kèm trích kết quả, mới trước',
    prompt.index('Việc "Việc số 2"') < prompt.index('Việc "Việc số 0"') and 'Kết quả' in prompt,
    prompt[-1500:],
)
check('tóm tắt chỉ của nhóm này', 'NHÓM_B_BÍ_MẬT' not in prompt)
check('tóm tắt có trần ký tự', len(summary_block(prompt)) <= TR.SUMMARY_CHARS + 400)
turn_count = len(team_db.turns(team_a['team_id']))
check('tóm tắt không mở lượt nào thêm (chỉ dựng chuỗi)', turn_count == 5, turn_count)

# Searching inside a team.
owner_says(team_a, 'Doanh thu tháng Mười tăng ĐỀU ở Việt Nam', 's1')
owner_says(team_b, 'Doanh thu nhóm B cũng tăng', 's2')
hits = runner.search(team_a['team_id'], 'doanh thu viet nam')
check(
    'tìm không phân biệt hoa thường và dấu, khớp mọi từ',
    len(hits) == 1 and 'Việt Nam' in hits[0]['snippet'],
    hits,
)
check(
    'tìm chỉ trong đúng nhóm',
    all('nhóm B' not in hit['snippet'] for hit in runner.search(team_a['team_id'], 'doanh thu')),
)
check("tìm 'deu' khớp 'ĐỀU' (đ thành d)", len(runner.search(team_a['team_id'], 'tang deu')) == 1)
check(
    'đoạn trích quanh chỗ khớp, có id để nhảy tới',
    hits[0]['id'] and hits[0]['snippet'].startswith('Doanh thu'),
)
owner_says(team_a, 'mở đầu ' * 40 + 'TỪ_KHOÁ_GIỮA ' + 'kết thúc ' * 40, 's3')
snippet = runner.search(team_a['team_id'], 'từ_khoá_giữa')[0]['snippet']
check(
    'tin dài: đoạn trích bao quanh chỗ khớp, có dấu ...',
    snippet.startswith('...')
    and 'TỪ_KHOÁ_GIỮA' in snippet
    and snippet.endswith('...')
    and len(snippet) <= 210,
    snippet,
)
for query in ('', ' ', 'a'):
    try:
        runner.search(team_a['team_id'], query)
        refused = False
    except team_store.TeamError:
        refused = True
    check(f'câu tìm quá ngắn bị từ chối: {query!r}', refused)
for n in range(80):
    owner_says(team_a, f'lặp lại số {n}', f'rep{n}')
newest = runner.search(team_a['team_id'], 'lap lai', limit=30)
check('giới hạn số kết quả, mới nhất trước', len(newest) == 30 and '79' in newest[0]['snippet'])

# Findings from the T4 review.
decomposed = unicodedata.normalize(
    'NFD', 'Đầu tin ' + 'chữ có dấu ' * 60 + 'hôm qua cửa hàng MẤT ĐIỆN cả buổi ' + 'đuôi ' * 60
)
owner_says(team_a, decomposed, 'nfd')
snippet = runner.search(team_a['team_id'], 'mat dien')[0]['snippet']
check(
    'review #2: tin gõ tổ hợp (NFD): đoạn trích vẫn chứa chỗ khớp',
    'MẤT ĐIỆN' in unicodedata.normalize('NFC', snippet),
    snippet,
)
batched = [
    m['content']
    for m in chat_store.team_search(team_a['session_id'], 'lap lai so 3', limit=5, batch=7)
]
check(
    'review #3: tìm đọc theo lô nhỏ vẫn ra đủ, mới trước',
    batched
    == ['lặp lại số 73', 'lặp lại số 63', 'lặp lại số 53', 'lặp lại số 43', 'lặp lại số 39'],
    batched,
)
chat_turn(team_a, 'Hỏi tiếp', 'c9')
prompt = engine.last_prompt()
check(
    'review #4: tóm tắt chỉ đúng hướng (lịch sử ở dưới)',
    'phần lịch sử ở dưới' in prompt and 'ở trên' not in summary_block(prompt),
    prompt[-2000:],
)

# Opening a team loads only the first page.
first_page = chat_store.get_team_messages_page(team_a['session_id'])
check(
    'mở nhóm: trang đầu 30 tin, có còn tin cũ hơn',
    len(first_page['messages']) == 30 and first_page['has_more'],
)

print(f"\n{'FAIL' if failures else 'PASS'} - test_team_history: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
