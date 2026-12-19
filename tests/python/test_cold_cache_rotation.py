"""Cold cache: when a long subscription thread sat idle until its prompt cache expired, Naota
starts a fresh thread from the saved transcript rather than writing the whole old thread back
into the cache.

    python tests/run.py cold_cache_rotation      (no network, no engine)

What is pinned:
1. compaction.cold_cache_rotates says yes only if the cache is certainly cold AND the new thread
   would be at most half of the old one; bad input never triggers it, and the size rule's
   anti-churn mark is honoured;
2. SessionStore.reply_activity gives the latest reply time and the transcript length;
3. KeepWarm.last_warm advances on a warm ping but not on a cold or failed one, so a chat that
   is being kept warm is never cut;
4. main._cold_cache_decision combines these and obeys NAOTA_COLD_ROTATE=0;
5. both subscription lanes that resume a native thread (Claude Code, Codex) consult it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-cold-cache-'))
LAYOUT = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
)
os.environ.update({var: str(SCRATCH / sub) for var, sub in LAYOUT})

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import cache_keepwarm  # noqa: E402
import compaction  # noqa: E402
from sessions import SessionStore  # noqa: E402

problems = []


def check(label, passed, detail=''):
    shown = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        problems.append(label)


HOUR = 3600
BIG = 400_000
TRANSCRIPT = 60_000
rotates = compaction.cold_cache_rotates

# Part 1: the decision itself.
check(
    'cache nguội, thread lớn, transcript ngắn: tạo thread mới', rotates(BIG, 2 * HOUR, TRANSCRIPT)
)
check('còn ấm (dưới một giờ): giữ', not rotates(BIG, 50 * 60, TRANSCRIPT))
check('đúng bằng TTL thì chưa tính là nguội', not rotates(BIG, HOUR, TRANSCRIPT))
check(
    'thread nhỏ: giữ, vì thread mới không xuống được một nửa',
    not rotates(100_000, 3 * HOUR, 20_000),
)
check('transcript to bằng thread: giữ', not rotates(200_000, 3 * HOUR, 300_000))
check(
    'transcript bị cắt giống bootstrap_prompt, nên transcript rất lớn vẫn vừa thread rất lớn',
    rotates(1_000_000, 3 * HOUR, 5_000_000),
)
bad_inputs = {
    'no context': (0, 3 * HOUR, TRANSCRIPT),
    'no idle': (BIG, 0, TRANSCRIPT),
    'no transcript': (BIG, 3 * HOUR, 0),
    'garbage': ('x', None, 'y'),
    'negative': (-5, -5, -5),
}
for case, args in bad_inputs.items():
    check(f'đầu vào hỏng thì giữ thread: {case}', not rotates(*args))
cold = (BIG, 3 * HOUR, TRANSCRIPT)
check('chống xoay liên tục: vừa xoay xong thì giữ', not rotates(*cold, msg_count=21, rotated_at=20))
check(
    'chống xoay liên tục: đã đi đủ xa từ lần trước thì xoay',
    rotates(*cold, msg_count=30, rotated_at=20),
)
check(
    'chống xoay liên tục: số đếm không đọc được thì không cản',
    rotates(*cold, msg_count='?', rotated_at=4),
)
five_min = 5 * 60
check(
    'TTL tự đặt được dùng đúng',
    rotates(BIG, 10 * 60, TRANSCRIPT, ttl_seconds=five_min)
    and not rotates(BIG, 4 * 60, TRANSCRIPT, ttl_seconds=five_min),
)
saved = compaction.cold_cache_saving(BIG, TRANSCRIPT)
expected = BIG - compaction.COLD_FIXED_TOKENS - 24_000
check('phần tiết kiệm = thread cũ trừ thread mới ước tính', saved == expected, str(saved))
check('phần tiết kiệm không bao giờ âm', compaction.cold_cache_saving(10, TRANSCRIPT) == 0)

# Part 2: reply_activity.
store = SessionStore(db_path=SCRATCH / 'reply-activity.db')
chat = store.create_session(brain='brain')
check('chat trống: chưa có giờ trả lời, chưa có chữ', store.reply_activity(chat) == (0.0, 0))
for role, text in (('user', 'hello'), ('assistant', 'hi there')):
    store.append_message(chat, role, text)
replied_at, length = store.reply_activity(chat)
check('giờ trả lời là tin assistant mới nhất', abs(replied_at - time.time()) < 60, str(replied_at))
check(
    'độ dài transcript gồm chữ của user và assistant',
    length == len('hello') + len('hi there'),
    str(length),
)

# Part 3: keep-warm.
now_box = [1_000_000.0]


class PingEngine:
    """Engine whose warm ping always returns the same canned result."""

    def __init__(self, result):
        self.result = result

    async def warm_ping(self):
        return {**self.result}


warmer = cache_keepwarm.KeepWarm(enabled=lambda: True, now=lambda: now_box[0])


def register(key, ping_result):
    warmer.note_turn(key, PingEngine(ping_result), prefix_tokens=80_000)


def wait_and_tick():
    now_box[0] += cache_keepwarm.PING_AFTER_S + 1
    asyncio.run(warmer.tick())


check('chưa có cửa sổ thì là 0', warmer.last_warm('nobody') == 0.0)
register('w', {'ok': True, 'cache_read': 80_000, 'cache_write': 10})
check('sau một lượt thật: là giờ lượt đó', warmer.last_warm('w') == 1_000_000.0)
wait_and_tick()
check('ping ấm thì mốc dời theo', warmer.last_warm('w') == now_box[0], str(warmer.last_warm('w')))
register('c', {'ok': True, 'cache_read': 0, 'cache_write': 80_000})
before = now_box[0]
wait_and_tick()
check('ping nguội thì mốc không dời', warmer.last_warm('c') == before)
register('f', {'ok': False, 'reason': 'boom'})
before = now_box[0]
wait_and_tick()
check('ping lỗi thì mốc không dời', warmer.last_warm('f') == before)

# Part 4: main._cold_cache_decision.
import main  # noqa: E402


class CannedStore:
    def __init__(self, last, chars):
        self.answer = (last, chars)

    def reply_activity(self, _sid):
        return self.answer


class FailingStore:
    def reply_activity(self, _sid):
        raise RuntimeError('db gone')


now = time.time()
idle_store = CannedStore(now - 3 * HOUR, TRANSCRIPT)
decide = main._cold_cache_decision

verdict = decide(idle_store, 's', BIG, {'msg_count': 9})
check(
    'quyết định: thread dài nguội thì xoay, kèm số phút nghỉ và phần tiết kiệm',
    verdict and verdict['idle_min'] >= 179 and verdict['saving'] > 0,
    str(verdict),
)
check(
    'quyết định: vừa trả lời gần đây thì giữ',
    decide(CannedStore(now - 60, TRANSCRIPT), 's', BIG, {}) == {},
)
check(
    'quyết định: chưa có câu trả lời nào thì giữ',
    decide(CannedStore(0, TRANSCRIPT), 's', BIG, {}) == {},
)
check('quyết định: kho lỗi thì giữ', decide(FailingStore(), 's', BIG, {}) == {})

main._KEEPWARM.windows['kept'] = cache_keepwarm._Window(
    key='kept', engine=object(), last_real_at=now - 3 * HOUR, last_warm_at=now - 10 * 60
)
check(
    'quyết định: keep-warm đã giữ ấm thì giữ',
    decide(idle_store, 'kept', BIG, {}, keepwarm=True) == {},
)
check(
    'quyết định: chỉ hỏi keep-warm khi làn đó có dùng',
    bool(decide(idle_store, 'kept', BIG, {}, keepwarm=False)),
)
main._KEEPWARM.windows.pop('kept', None)

os.environ['NAOTA_COLD_ROTATE'] = '0'
check('NAOTA_COLD_ROTATE=0 thì tắt luật này', decide(idle_store, 's', BIG, {}) == {})
del os.environ['NAOTA_COLD_ROTATE']

chat_line = main._cold_cache_note({'idle_min': 130, 'saving': 250_000}, BIG)
check(
    'dòng báo trong chat ghi cỡ thread và phần tiết kiệm',
    '400,000' in chat_line and '250,000' in chat_line,
    chat_line,
)
check(
    'dòng báo không có em dash hay en dash',
    all(dash not in chat_line for dash in ('\u2014', '\u2013')),
)

# Part 5: both lanes are wired to it.
main_source = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
check(
    'làn Claude Code hỏi luật này, có keep-warm',
    '_cold_cache_rotate(t.ws, t.store, t.sid, t.trace, "claude-code", used, t.row, True)'
    in main_source,
)
check(
    'làn Claude Code chỉ dùng cỡ thread đã đo',
    'measured = t.row.get("last_context_provider") == "claude-code"' in main_source
    and 'and not too_long and measured\n            and await _cold_cache_rotate' in main_source,
)
check(
    'làn Codex hỏi luật này, cũng chỉ với cỡ thread đã đo',
    'if (thread and measured and not t.thread_full(used)' in main_source
    and '_cold_cache_rotate(t.ws, t.store, t.sid, t.trace, "codex", used, t.row)' in main_source,
)
check('lần xoay ghi lại lý do', '"reason": "cold_cache"' in main_source)

if problems:
    print(f'\nFAIL - {len(problems)} test: {problems}')
    sys.exit(1)
print('\nOK - test_cold_cache_rotation')
