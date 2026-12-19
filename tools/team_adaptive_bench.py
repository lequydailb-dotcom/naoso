"""Bộ đo T4 cho nhóm chat thích nghi, chạy hoàn toàn bằng engine giả (không tốn lượt model nào).

    python tools/team_adaptive_bench.py                       # 12 nhóm, mỗi nhóm 1.500 tin
    python tools/team_adaptive_bench.py --runs 30 --teams 12 --messages 1500 --reactions 1500 \\
        --out exports/reviews/team-adaptive/t4-bench.json

Cách chạy: tạo một thư mục state mới tinh và một brain tạm có nhiều trợ lý, rồi gọi thẳng `main.app` trong cùng tiến
trình qua httpx ASGITransport (không mở cổng, không ra mạng). Mọi chỗ có thể dựng engine thật (nhóm, Claude, Codex,
Cộng hưởng, phán xử, quét nhịp) đều được thay bằng hàm từ chối; các lượt nhóm, lô phán xử, lượt quét đi qua engine
giả có đếm số lần.

Những gì được ghi lại:
- thời gian trả lời p50/p95 phía server của trang nhóm, trang tin, reaction trong nhóm, reaction chat riêng và khung
  nhịp của trợ lý;
- độ trễ event loop đo bằng đồng hồ 10 ms chạy suốt pha tải đồng thời (request, lô phán xử, nhịp), lấy p95 và lớn
  nhất, cùng cách với tests/python/test_resonance_perf.py;
- số lượt model giả theo từng loại;
- số câu SQL đọc và ghi cho mỗi thao tác, đếm qua trace callback của sqlite3 trên mọi kết nối mở sau lúc bật đếm;
- chi phí vẽ: .venv không có Playwright nên chỉ chạy các hàm vẽ thuần của dashboard dưới node
  (tools/team_adaptive_ui_bench.js). Con số đó không có layout hay paint, kết quả có ghi rõ điều này.

Đây là số đo máy local, không thay cho số đo trên VPS (xem tools/team_adaptive_vps_measure.py, chưa chạy).

Test T4 dùng lại `install_guards(main)` và `FakeModels` ở đây để có chung một bộ chốt chặn engine thật.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[1]

# Các biến môi trường mà chốt trung tâm (tests/run.py, tests/python/_paths.py) cũng bật: có chúng thì Judge từ chối
# hàm hỏi model chưa đánh dấu giả, còn main không dựng engine phán xử, engine học và engine nhóm thật.
FAKE_ENGINE_FLAGS = (
    'NAOTA_NO_REAL_JUDGE_ENGINE',
    'NAOTA_NO_REAL_REVIEW_ENGINE',
    'NAOTA_NO_REAL_TEAM_ENGINE',
)

# Thuộc tính của main trỏ tới bộ dựng engine thật, bị thay bằng hàm từ chối.
BLOCKED_MAIN_BUILDERS = (
    'claude_engine',
    'CodexCLI',
    '_resonance_engine',
    '_reply_policy_sandbox_engine',
)

# Pha chỉ có request phải kéo dài ít nhất chừng này giây, để đồng hồ 10 ms gom được cỡ 150 mẫu.
MIN_REQUEST_PHASE_SECONDS = 1.5

REACTION_VALUES = ('like', 'love', 'haha', 'wow', 'sad', 'angry')

OP_TEAM_PAGE = 'GET /teams/{id} (trang nhóm)'
OP_MESSAGE_PAGE = 'GET /teams/{id}/messages (trang tin)'
OP_TEAM_REACTION = 'POST reaction nhóm'
OP_DM_REACTION = 'POST reaction chat riêng'
OP_PULSE_FRAME = 'GET /agents/{slug}/pulse (khung nhịp)'


class SqlCounter:
    """Đếm số câu đọc và ghi trên các kết nối sqlite3 mở sau `attach()`; chỉ đếm khi `active` bật."""

    READ_VERBS = ('SELECT', 'WITH')
    WRITE_VERBS = ('INSERT', 'UPDATE', 'DELETE', 'REPLACE')

    def __init__(self):
        self.read_count = 0
        self.write_count = 0
        self.active = False
        self._guard = threading.Lock()

    def on_statement(self, sql: str) -> None:
        if not self.active:
            return
        verb = sql.lstrip()[:10].upper()
        is_read = verb.startswith(self.READ_VERBS)
        is_write = not is_read and verb.startswith(self.WRITE_VERBS)
        with self._guard:
            self.read_count += is_read
            self.write_count += is_write

    def attach(self) -> None:
        """Bọc sqlite3.connect để mọi kết nối mới đều gắn trace callback của bộ đếm này."""
        counter = self
        real_connect = sqlite3.connect

        class TracedConnection(sqlite3.Connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.set_trace_callback(counter.on_statement)

        def traced_connect(*args, **kwargs):
            kwargs.setdefault('factory', TracedConnection)
            return real_connect(*args, **kwargs)

        sqlite3.connect = traced_connect

    def clear(self) -> None:
        with self._guard:
            self.read_count = 0
            self.write_count = 0

    def totals(self) -> tuple:
        with self._guard:
            return self.read_count, self.write_count


class RealEngineBlocked(AssertionError):
    pass


# Mỗi lần có đường nào định dựng engine thật (và bị chặn) thì thêm một mốc thời gian; báo cáo đếm số mốc này.
REAL_ATTEMPTS: list = []


def _refuse_real_engine(*_args, **_kwargs):
    REAL_ATTEMPTS.append(time.time())
    raise RealEngineBlocked('a REAL engine was built or called; T4 harnesses only run fake engines')


async def _announce_start(request: dict) -> None:
    hook = request.get('engine_started')
    if not callable(hook):
        return
    pending = hook()
    if asyncio.iscoroutine(pending):
        await pending


class FakeModels:
    """Engine giả cho lượt nhóm, lô phán xử, lượt quét nhịp và lượt học; mỗi loại có bộ đếm riêng."""

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.team_calls = 0
        self.judge_calls = 0
        self.scan_calls = 0
        self.review_calls = 0
        self.judge_verdict = 'silent'
        self.team_text = None
        self.team_error = None
        self._counter_lock = threading.Lock()

    def _increment(self, counter_name: str) -> None:
        with self._counter_lock:
            setattr(self, counter_name, getattr(self, counter_name) + 1)

    async def _pause(self) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)

    def _runner(self, counter_name: str, make_reply):
        async def run(request):
            await _announce_start(request)
            self._increment(counter_name)
            await self._pause()
            return make_reply()

        return 'fake', 'fake-model', run

    @staticmethod
    def _reply(text: str) -> dict:
        return {'text': text, 'tokens_in': 1, 'tokens_out': 1}

    def team_engine_for(self, team, key, role):
        def reply():
            if self.team_error is not None:
                raise self.team_error
            return self._reply(self.team_text or f'{key} {role}: trả lời giả')

        return self._runner('team_calls', reply)

    async def judge_ask(self, prompt, purpose='', started=None):
        if callable(started):
            started()
        self._increment('judge_calls')
        await self._pause()
        listed_agents = re.findall(r'^- \[([^\]]+)\]', prompt, re.M)
        decisions = [
            {'agent_key': agent, 'verdict': self.judge_verdict, 'score': 0.2, 'reason': 'giả'}
            for agent in listed_agents
        ]
        return json.dumps({'decisions': decisions})

    def pulse_engine_for(self, key, ctx, purpose):
        return self._runner(
            'scan_calls', lambda: self._reply('{"action": "none", "reason": "giả"}')
        )

    def review_engine_for(self, key, ctx, purpose):
        """Lượt học (xét reaction, tự rà soát): trả JSON rỗng nhưng hợp lệ nên không thay đổi gì."""
        return self._runner(
            'review_calls',
            lambda: self._reply('{"consumed": [], "changes": [], "reason": "giả"}'),
        )

    def total(self) -> int:
        return sum((self.team_calls, self.judge_calls, self.scan_calls, self.review_calls))


def install_guards(main, fakes: FakeModels | None = None) -> FakeModels:
    """Chặn mọi bộ dựng engine thật trong `main`, nối các lượt nhóm, phán xử, quét, học vào engine giả."""
    if fakes is None:
        fakes = FakeModels()
    # Bench không chạy qua tests/run.py nên phải tự bật các cờ của chốt trung tâm.
    for flag in FAKE_ENGINE_FLAGS:
        os.environ[flag] = '1'
    import agent_judge  # noqa: WPS433

    fake_judge = agent_judge.mark_test_fake(fakes.judge_ask)
    main.team_engine.build = _refuse_real_engine
    for attr in BLOCKED_MAIN_BUILDERS:
        setattr(main, attr, _refuse_real_engine)
    main._TEAM_API.deps.engine_for = fakes.team_engine_for
    main._team_engine_for = fakes.team_engine_for
    main._agent_judge_ask = fake_judge
    main._pulse_engine_for = fakes.pulse_engine_for
    if hasattr(main, '_learn_engine_for'):
        main._learn_engine_for = fakes.review_engine_for
    live_judge = main._agent_judge()
    if live_judge is not None:
        live_judge.ask = fake_judge
    return fakes


def guards_hold(main) -> list:
    """Trả về các lối dựng engine thật còn hở; danh sách rỗng nghĩa là đã chặn hết."""
    open_paths = [
        attr for attr in BLOCKED_MAIN_BUILDERS if getattr(main, attr) is not _refuse_real_engine
    ]
    if main.team_engine.build is not _refuse_real_engine:
        open_paths.append('team_engine.build')
    open_paths.extend(flag for flag in FAKE_ENGINE_FLAGS if os.environ.get(flag) != '1')
    live_judge = main._agent_judge()
    if live_judge is not None and not getattr(live_judge.ask, 'naota_test_fake', False):
        open_paths.append('judge.ask (chưa đánh dấu giả)')
    return open_paths


def _write_brain(root: Path, agent_count: int) -> tuple:
    brain_dir = root / 'brain'
    agents_dir = brain_dir / 'agents'
    agents_dir.mkdir(parents=True)
    slugs = []
    for number in range(agent_count):
        slug = f'tro-ly-{number:02d}'
        card = f'---\nname: Trợ lý {number:02d}\nrole: Thành viên số {number}\n---\nBạn là trợ lý số {number}.\n'
        (agents_dir / f'{slug}.md').write_text(card, encoding='utf-8', newline='\n')
        slugs.append(slug)
    return brain_dir, slugs


def _percentile(samples, fraction):
    """Phần tử gần nhất theo hạng (không nội suy); danh sách rỗng cho 0."""
    if not samples:
        return 0.0
    ordered = sorted(samples)
    last = len(ordered) - 1
    rank = int(round(fraction * last))
    return ordered[max(0, min(rank, last))]


def _latency_summary(samples) -> dict:
    if not samples:
        return {'p50_ms': 0.0, 'p95_ms': 0.0, 'max_ms': 0.0, 'runs': 0}
    return {
        'p50_ms': round(statistics.median(samples), 2),
        'p95_ms': round(_percentile(samples, 0.95), 2),
        'max_ms': round(max(samples), 2),
        'runs': len(samples),
    }


def _elapsed_ms(since: float) -> float:
    return (time.perf_counter() - since) * 1000.0


class LoopStallSampler:
    """Công cụ chẩn đoán (--stall-watch): một luồng phụ canh nhịp tim của event loop; khi loop bị giữ quá `limit` giây
    thì chụp ngăn xếp của luồng loop và cộng dồn theo các khung sâu nhất nằm trong server/."""

    def __init__(self, limit: float = 0.05):
        self.limit = limit
        self.last_beat = time.perf_counter()
        self.loop_thread_id = None
        self.samples: dict = {}
        self.armed = False
        self._halt = threading.Event()

    async def heartbeat(self, stop: asyncio.Event) -> None:
        self.loop_thread_id = threading.get_ident()
        while not stop.is_set():
            self.last_beat = time.perf_counter()
            await asyncio.sleep(0.005)

    def _stack_label(self, frame) -> str:
        import traceback

        stack = traceback.extract_stack(frame)
        ours = [entry for entry in stack if Path(entry.filename).parent.name == 'server']
        if not ours:
            tip = stack[-1]
            return f'{Path(tip.filename).name}:{tip.lineno} {tip.name}'
        innermost = reversed(ours[-4:])
        return ' < '.join(f'{Path(e.filename).name}:{e.lineno} {e.name}' for e in innermost)

    def _loop_is_stalled(self) -> bool:
        if not self.armed or self.loop_thread_id is None:
            return False
        return time.perf_counter() - self.last_beat >= self.limit

    def watch(self) -> None:
        while not self._halt.is_set():
            time.sleep(self.limit / 2)
            if not self._loop_is_stalled():
                continue
            frame = sys._current_frames().get(self.loop_thread_id)
            if frame is None:
                continue
            label = self._stack_label(frame)
            self.samples[label] = self.samples.get(label, 0) + 1
            # Chỉ lấy một mẫu cho mỗi lần bị giữ, đợi nhịp tim nhảy rồi mới canh tiếp; chụp dồn dập sẽ giành GIL
            # với chính event loop đang cần đo.
            frozen_beat = self.last_beat
            while self.last_beat == frozen_beat and not self._halt.is_set():
                time.sleep(self.limit)

    def start(self):
        threading.Thread(target=self.watch, daemon=True).start()

    def stop(self) -> dict:
        self._halt.set()
        busiest = sorted(self.samples.items(), key=lambda item: item[1], reverse=True)
        return dict(busiest[:15])


async def _measure_loop_lag(stop: asyncio.Event, lags_ms: list, period: float = 0.01) -> None:
    """Ngủ `period` giây liên tục; phần ngủ quá giờ chính là độ trễ của event loop."""
    while not stop.is_set():
        slept_from = time.perf_counter()
        await asyncio.sleep(period)
        overshoot = time.perf_counter() - slept_from - period
        lags_ms.append(max(0.0, overshoot) * 1000.0)


def _run_ui_bench(opts) -> dict:
    script = REPO_DIR / 'tools' / 'team_adaptive_ui_bench.js'
    command = ['node', str(script)]
    command += ['--teams', str(opts.teams)]
    command += ['--messages', str(min(200, opts.messages))]
    command += ['--runs', str(max(3, opts.runs // 3))]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, encoding='utf-8', timeout=600
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'available': False, 'error': f'{type(exc).__name__}: {exc}'}
    if done.returncode:
        return {'available': False, 'error': done.stderr[-800:]}
    try:
        last_line = done.stdout.strip().splitlines()[-1]
        return json.loads(last_line)
    except (IndexError, ValueError):
        return {'available': False, 'error': done.stdout[-800:]}


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--teams', type=int, default=12)
    parser.add_argument('--messages', type=int, default=1500, help='số tin mỗi nhóm')
    parser.add_argument(
        '--reactions', type=int, default=1500, help='tổng reaction của chủ seed sẵn'
    )
    parser.add_argument('--agents', type=int, default=8)
    parser.add_argument('--runs', type=int, default=30)
    parser.add_argument('--concurrency', type=int, default=8)
    parser.add_argument(
        '--judge-messages',
        type=int,
        default=24,
        help='tin không @ gửi đồng thời (mở lô phán xử)',
    )
    parser.add_argument('--pulse-ticks', type=int, default=5)
    parser.add_argument(
        '--fake-delay',
        type=float,
        default=0.005,
        help='thời gian giả của một lượt model (giây)',
    )
    parser.add_argument('--no-ui', action='store_true')
    parser.add_argument(
        '--stall-watch',
        action='store_true',
        help='chụp ngăn xếp luồng event loop mỗi lần bị giữ quá 50 ms (chẩn đoán)',
    )
    parser.add_argument(
        '--asyncio-debug',
        action='store_true',
        help='in callback giữ event loop lâu hơn 40 ms (chẩn đoán nguồn lag)',
    )
    parser.add_argument('--out', default='')
    return parser.parse_args(argv)


def _count_rows(db_file: Path, sql: str) -> int:
    with sqlite3.connect(db_file) as conn:
        return conn.execute(sql).fetchone()[0]


class _BenchRun:
    """Một lần chạy bench: dựng dữ liệu, đo từng thao tác rồi đo các pha tải, kết quả gom vào `report`."""

    def __init__(self, opts, main, pulse_mod, resonance_mod, httpx_mod, brain, slugs, fakes, sql):
        self.opts = opts
        self.main = main
        self.pulse_mod = pulse_mod
        self.resonance_mod = resonance_mod
        self.httpx = httpx_mod
        self.brain = brain
        self.slugs = slugs
        self.fakes = fakes
        self.sql = sql
        self.query = {'brain': str(brain)}
        self.sampler = LoopStallSampler() if opts.stall_watch else None
        self.published_types: list = []
        self.report: dict = {}
        self.client = None
        self.teams: list = []
        self.agent_replies: list = []  # (team, message_id, agent_key)
        self.dm_replies: list = []  # (session_id, message_id, slug)
        self.asleep: list = []
        self.awake: list = []
        self._nonce_seq = 0
        self.request_ms: list = []
        self.tick_results: list = []
        self.tick_ms: list = []

    @property
    def team_db(self) -> Path:
        return Path(os.environ['NAOTA_STATE_DIR']) / 'team.sqlite3'

    def _fresh_nonce(self) -> str:
        self._nonce_seq += 1
        return f'bench-{self._nonce_seq}'

    async def _wait_team_jobs(self) -> None:
        await self.main._TEAM_API.runner().wait_background()

    # -- dựng dữ liệu --

    async def _create_teams(self) -> None:
        member_count = min(4, len(self.slugs))
        for index in range(self.opts.teams):
            members = [self.slugs[(index + k) % len(self.slugs)] for k in range(member_count)]
            payload = {'name': f'Nhóm {index:02d}', 'members': members, 'leader_slug': members[0]}
            resp = await self.client.post('/teams', params=self.query, json=payload)
            assert resp.status_code == 200, resp.text[:300]
            team = resp.json()['team']
            caps = {'caps': {'daily_turns': 100000, 'judge_daily': 100000}}
            await self.client.post(f"/teams/{team['team_id']}/caps", params=self.query, json=caps)
            self.teams.append(team)

    def _register_agents(self):
        store = self.main._resonance_store()
        owner = self.resonance_mod.Principal(
            'owner', 'owner', self.main._brain_key(str(self.brain))
        )
        for index, slug in enumerate(self.slugs):
            store.agent_register(owner, slug)
            if index % 2 == 0:
                store.agent_set_enabled(owner, slug, True)
        return store

    def _seed_team_history(self, chat_store, team_api) -> None:
        for team in self.teams:
            member_keys = [row['agent_key'] for row in team_api.members(team['team_id'])]
            for k in range(self.opts.messages):
                if k % 2:
                    speaker = member_keys[k % len(member_keys)]
                    message_id, _ = chat_store.append_team_message(
                        team['session_id'],
                        'assistant',
                        f'Trả lời {k} của {speaker}',
                        author_kind='agent',
                        author_ref=speaker,
                    )
                    self.agent_replies.append((team, message_id, speaker))
                    continue
                chat_store.append_team_message(
                    team['session_id'],
                    'user',
                    f'Tin {k}: doanh thu, kế hoạch số {k}',
                    author_kind='owner',
                    client_msg_id=f"seed-{team['team_id']}-{k}",
                )

    def _seed_owner_reactions(self, team_api) -> None:
        # Các reaction này đi thẳng vào kho, giống như chủ đã thả từ trước.
        for n, (team, message_id, agent_key) in enumerate(
            self.agent_replies[: self.opts.reactions]
        ):
            team_api.set_reaction_ex(
                team_id=team['team_id'],
                session_id=team['session_id'],
                message_id=message_id,
                agent_key=agent_key,
                task_id=None,
                content_sha='seed',
                value=REACTION_VALUES[n % 6],
                reasons=[],
                comment='',
                nonce=f'seed-r-{n}',
            )

    async def _measure_outbox(self) -> None:
        # Reaction vừa seed còn ở trạng thái `pending`, giống lúc kho hỏng lâu rồi mới chạy lại. Đầu tiên đo thời gian
        # bộ chiếu xả hết phần tồn (mỗi lượt tối đa 200 dòng); sau đó đo một lượt chiếu khi đã ổn định, lúc chỉ còn
        # đối soát những reaction đang chờ xem xét. Khi phần L chưa ghép, các reaction đó không bao giờ được xử lý nên
        # lượt đối soát này lặp lại ở mọi nhịp 30 giây.
        projector = self.main._feedback_projector()
        pending_sql = "SELECT COUNT(*) FROM team_reaction_log WHERE effect_state='pending'"
        rounds = 0
        drain_started = time.perf_counter()
        while rounds < 200:
            rounds += 1
            await asyncio.to_thread(projector.project_pending)
            if not _count_rows(self.team_db, pending_sql):
                break
        drain_seconds = time.perf_counter() - drain_started
        steady_ms = []
        for _ in range(3):
            began = time.perf_counter()
            await asyncio.to_thread(projector.project_pending)
            steady_ms.append(_elapsed_ms(began))
        still_open = _count_rows(
            self.team_db,
            "SELECT COUNT(*) FROM team_reactions WHERE status IN ('pending_review','reviewing')",
        )
        self.report['outbox'] = {
            'seeded_pending': min(self.opts.reactions, len(self.agent_replies)),
            'drain_rounds': rounds,
            'drain_seconds': round(drain_seconds, 2),
            'open_reactions_after': still_open,
            'steady_project_pending_ms': [round(ms, 1) for ms in steady_ms],
            'note': "chi phí một lần chiếu mỗi nhịp khi còn reaction 'Chờ xem xét' (tối đa 200 dòng "
            'đối soát mỗi nhịp)',
        }

    def _seed_pulse_rows(self, resonance, team_api) -> None:
        # Với trợ lý đang bật: một nửa số ngữ cảnh nhóm cho ngủ đông, nửa còn lại đến hạn ngay để tick có việc quét.
        pulse = self.pulse_mod
        pulse_store = self.main._pulse_store()
        pulse.ensure(pulse_store)
        seeded_at = time.time()
        for team in self.teams:
            context = f"team:{team['team_id']}"
            for member in team_api.members(team['team_id']):
                agent_key = member['agent_key']
                if not (resonance.agent_any(agent_key) or {}).get('enabled'):
                    continue
                pulse.ensure_row(pulse_store, agent_key, context, at=seeded_at)
                put_to_sleep = (len(self.awake) + len(self.asleep)) % 2 == 0
                with pulse_store._Tx(pulse_store) as conn:
                    if put_to_sleep:
                        conn.execute(
                            "UPDATE agent_pulse SET state='hibernating', tier=?, next_due_at=NULL WHERE "
                            'agent_key=? AND context_ref=?',
                            (pulse.HIBERNATE, agent_key, context),
                        )
                    else:
                        conn.execute(
                            'UPDATE agent_pulse SET next_due_at=? WHERE agent_key=? AND context_ref=?',
                            (seeded_at - 1, agent_key, context),
                        )
                (self.asleep if put_to_sleep else self.awake).append((agent_key, context))

    def _seed_direct_chats(self, chat_store) -> None:
        for slug in self.slugs:
            session_id = chat_store.create_session(brain=str(self.brain), channel=f'agent:{slug}')
            for k in range(20):
                chat_store.append_message(session_id, 'user', f'Hỏi {k}')
                answer_id = chat_store.append_message(
                    session_id, 'assistant', f'Đáp {k} của {slug}'
                )
                self.dm_replies.append((session_id, answer_id, slug))

    async def _seed_world(self) -> float:
        began = time.perf_counter()
        await self._create_teams()
        resonance = self._register_agents()
        chat_store = self.main.get_store()
        team_api = self.main._TEAM_API.teams()
        self._seed_team_history(chat_store, team_api)
        self._seed_owner_reactions(team_api)
        await self._measure_outbox()
        self._seed_pulse_rows(resonance, team_api)
        self._seed_direct_chats(chat_store)
        return time.perf_counter() - began

    # -- các thao tác được đo --

    def _build_operations(self) -> dict:
        focus = self.teams[len(self.teams) // 2]
        team_url = f"/teams/{focus['team_id']}"
        focus_replies = [row for row in self.agent_replies if row[0]['team_id'] == focus['team_id']]
        pulse_slug = self.slugs[0]
        client, query = self.client, self.query

        def team_reaction(i):
            message_id = focus_replies[i % len(focus_replies)][1]
            body = {'value': REACTION_VALUES[i % 6], 'nonce': self._fresh_nonce()}
            return client.post(
                f'{team_url}/messages/{message_id}/reaction', params=query, json=body
            )

        def dm_reaction(i):
            session_id, message_id, _ = self.dm_replies[i % len(self.dm_replies)]
            body = {'value': REACTION_VALUES[(i + 1) % 6], 'nonce': self._fresh_nonce()}
            return client.post(
                f'/sessions/{session_id}/messages/{message_id}/reaction', params=query, json=body
            )

        return {
            OP_TEAM_PAGE: lambda i: client.get(team_url, params=query),
            OP_MESSAGE_PAGE: lambda i: client.get(f'{team_url}/messages', params=query),
            OP_TEAM_REACTION: team_reaction,
            OP_DM_REACTION: dm_reaction,
            OP_PULSE_FRAME: lambda i: client.get(f'/agents/{pulse_slug}/pulse', params=query),
        }

    async def _measure_sequential(self, operations) -> tuple:
        latency, sql_usage = {}, {}
        for label, call in operations.items():
            warmup = await call(0)
            assert warmup.status_code == 200, (label, warmup.status_code, warmup.text[:300])
            timings, reads, writes = [], [], []
            for i in range(1, self.opts.runs + 1):
                self.sql.clear()
                self.sql.active = True
                began = time.perf_counter()
                resp = await call(i)
                timings.append(_elapsed_ms(began))
                self.sql.active = False
                read_n, write_n = self.sql.totals()
                reads.append(read_n)
                writes.append(write_n)
                assert resp.status_code == 200, (label, resp.status_code, resp.text[:300])
            latency[label] = _latency_summary(timings)
            sql_usage[label] = {
                'sql_reads_median': statistics.median(reads),
                'sql_reads_max': max(reads),
                'sql_writes_median': statistics.median(writes),
                'sql_writes_max': max(writes),
            }
        return latency, sql_usage

    # -- các nguồn tải --

    async def _request_worker(self, operations, worker_no, offset=1000) -> None:
        labels = list(operations)
        for i in range(self.opts.runs):
            call = operations[labels[(worker_no + i) % len(labels)]]
            began = time.perf_counter()
            resp = await call(offset + worker_no * 1000 + i)
            self.request_ms.append(_elapsed_ms(began))
            assert resp.status_code == 200, resp.text[:300]

    async def _judge_wave(self, tag='jw') -> None:
        posts = []
        for i in range(self.opts.judge_messages):
            team = self.teams[i % len(self.teams)]
            body = {
                'text': f'Cả nhóm ơi, ai xem giúp kế hoạch doanh thu số {i} được không?',
                'client_msg_id': f'{tag}-{i}',
            }
            posts.append(
                self.client.post(f"/teams/{team['team_id']}/messages", params=self.query, json=body)
            )
        results = await asyncio.gather(*posts)
        failed = [resp.text[:200] for resp in results if resp.status_code != 200]
        assert not failed, failed

    async def _pulse_wave(self) -> None:
        host = self.main._pulse_host()
        for _ in range(self.opts.pulse_ticks):
            began = time.perf_counter()
            self.tick_results.append(await host.tick())
            self.tick_ms.append(_elapsed_ms(began))
            await asyncio.sleep(0.02)
        began = time.perf_counter()
        await host.wait_idle(60)
        # Ghi số âm để phân biệt: đây là thời gian chờ các lần thức chạy xong, không phải một tick.
        self.tick_ms.append(-_elapsed_ms(began))

    async def _requests_only(self, operations) -> None:
        # Máy nhanh (CI) xong một đợt trong chưa tới nửa giây, đồng hồ 10 ms chỉ lấy được vài chục mẫu, không đủ để
        # nói về p95. Vì thế lặp lại các đợt cho tới khi đủ thời gian tối thiểu; ngưỡng đánh giá không đổi.
        began = time.perf_counter()
        while True:
            workers = (
                self._request_worker(operations, w, 500000) for w in range(self.opts.concurrency)
            )
            await asyncio.gather(*workers)
            if time.perf_counter() - began >= MIN_REQUEST_PHASE_SECONDS:
                return

    async def _with_lag_probe(self, work) -> tuple:
        probe_done, lags = asyncio.Event(), []
        probe = asyncio.create_task(_measure_loop_lag(probe_done, lags))
        began = time.perf_counter()
        await work()
        await self._wait_team_jobs()
        seconds = time.perf_counter() - began
        probe_done.set()
        await probe
        return seconds, lags

    async def _measure_isolated(self, operations) -> dict:
        # Đo riêng từng nguồn tải để biết nguồn nào giữ event loop.
        phases = (
            ('requests_only', lambda: self._requests_only(operations)),
            ('judge_wave_only', lambda: self._judge_wave('iso')),
            ('pulse_ticks_only', self._pulse_wave),
        )
        per_source = {}
        for label, work in phases:
            seconds, lags = await self._with_lag_probe(work)
            ticks = [round(ms, 1) for ms in self.tick_ms] if label == 'pulse_ticks_only' else None
            per_source[label] = {
                'seconds': round(seconds, 2),
                'tick_ms': ticks,
                'lag_p95_ms': round(_percentile(lags, 0.95), 2),
                'lag_max_ms': round(max(lags) if lags else 0.0, 2),
                'samples': len(lags),
            }
        return per_source

    def _fake_call_counts(self) -> tuple:
        return self.fakes.team_calls, self.fakes.judge_calls, self.fakes.scan_calls

    async def _measure_concurrent(self, operations) -> dict:
        self.request_ms.clear()
        self.tick_results.clear()
        self.tick_ms.clear()
        before = self._fake_call_counts()

        async def everything():
            workers = [self._request_worker(operations, w) for w in range(self.opts.concurrency)]
            await asyncio.gather(*workers, self._judge_wave(), self._pulse_wave())

        seconds, lags = await self._with_lag_probe(everything)
        after = self._fake_call_counts()
        claims = sum(int((tick or {}).get('claims') or 0) for tick in self.tick_results)
        return {
            'seconds': round(seconds, 2),
            'workers': self.opts.concurrency,
            'requests': len(self.request_ms),
            'request_latency': _latency_summary(self.request_ms),
            'event_loop_lag': {
                'probe_period_ms': 10,
                'samples': len(lags),
                'p50_ms': round(_percentile(lags, 0.5), 2),
                'p95_ms': round(_percentile(lags, 0.95), 2),
                'max_ms': round(max(lags) if lags else 0.0, 2),
            },
            'fake_model_calls': {
                'team_turns': after[0] - before[0],
                'judge_batches': after[1] - before[1],
                'pulse_scans': after[2] - before[2],
            },
            'judge_messages': self.opts.judge_messages,
            'pulse_ticks': self.opts.pulse_ticks,
            'pulse_claims': claims,
            'pulse_tick_ms': [round(ms, 1) for ms in self.tick_ms],
            'pulse_note': (
                'lần thức chạy code trước; không có cơ hội mới thì không gọi model '
                '(thiết kế 5.5), nên pulse_scans có thể bằng 0 dù có lần thức'
            ),
        }

    def _dataset_info(self) -> dict:
        opts = self.opts
        return {
            'teams': opts.teams,
            'messages_per_team': opts.messages,
            'messages_total': opts.teams * opts.messages,
            'owner_reactions_seeded': min(opts.reactions, len(self.agent_replies)),
            'agents': opts.agents,
            'agents_resonance_on': len(self.slugs[::2]),
            'team_contexts_asleep': len(self.asleep),
            'team_contexts_due': len(self.awake),
            'dm_sessions': len(self.slugs),
        }

    async def run(self) -> None:
        async def capture_event(event):
            self.published_types.append(event.get('type'))

        self.main._CHAT_RUNTIME.publish = capture_event
        sampler_stop = asyncio.Event()
        if self.sampler is not None:
            self.sampler.start()
            asyncio.create_task(self.sampler.heartbeat(sampler_stop))
        transport = self.httpx.ASGITransport(app=self.main.app)
        async with self.httpx.AsyncClient(
            transport=transport, base_url='http://127.0.0.1:8080', timeout=120
        ) as client:
            self.client = client
            seed_seconds = await self._seed_world()
            operations = self._build_operations()
            if self.sampler is not None:
                self.sampler.armed = True
            latency, sql_usage = await self._measure_sequential(operations)
            await self._wait_team_jobs()
            isolated = await self._measure_isolated(operations)
            concurrent = await self._measure_concurrent(operations)
            pool = self.main._TEAM_API.runner()
            fakes = self.fakes
            self.report.update(
                {
                    'seed_seconds': round(seed_seconds, 2),
                    'api_sequential': latency,
                    'store_io_per_op': sql_usage,
                    'isolated_load_lag': isolated,
                    'concurrent_phase': concurrent,
                    'fake_model_calls_total': {
                        'team_turns': fakes.team_calls,
                        'judge_batches': fakes.judge_calls,
                        'pulse_scans': fakes.scan_calls,
                        'review_turns': fakes.review_calls,
                    },
                    'pool': {
                        'max_parallel_teams': pool.max_parallel_teams,
                        'held_after': len(pool._pool),
                    },
                    'dataset': self._dataset_info(),
                    'ws_events_published': len(self.published_types),
                }
            )


def _prepare_environment(state_dir: Path) -> None:
    os.environ['NAOTA_STATE_DIR'] = str(state_dir)
    os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
    for flag in FAKE_ENGINE_FLAGS:  # cùng chốt trung tâm như tests/run.py
        os.environ[flag] = '1'
    # Tắt nhịp nền của scheduler: bench tự gọi tick khi cần.
    os.environ['NAOTA_PULSE_TICK_PAUSED'] = '1'
    os.environ['NAOTA_RESONANCE_TICK_PAUSED'] = '1'
    state_dir.mkdir()


def _machine_info() -> dict:
    return {
        'platform': platform.platform(),
        'python': platform.python_version(),
        'processor': platform.processor(),
        'cpu_count': os.cpu_count(),
    }


def main_bench(argv=None) -> dict:
    opts = _parse_args(argv)
    workdir = Path(tempfile.mkdtemp(prefix='naota-t4-bench-'))
    _prepare_environment(workdir / 'state')
    brain, slugs = _write_brain(workdir, opts.agents)
    # Bật bộ đếm SQL trước khi import main để cả các kết nối main mở lúc khởi động cũng được đếm.
    sql = SqlCounter()
    sql.attach()
    sys.path.insert(0, str(REPO_DIR / 'server'))
    import main as naota_main  # noqa: E402
    import agent_pulse  # noqa: E402
    import httpx  # noqa: E402
    import resonance_store  # noqa: E402

    fakes = install_guards(naota_main, FakeModels(delay=opts.fake_delay))
    leaks = guards_hold(naota_main)
    assert not leaks, leaks
    bench = _BenchRun(
        opts, naota_main, agent_pulse, resonance_store, httpx, brain, slugs, fakes, sql
    )

    if opts.asyncio_debug:
        import logging

        logging.basicConfig(level=logging.WARNING)

        async def run_with_slow_callback_log():
            asyncio.get_running_loop().slow_callback_duration = 0.04
            await bench.run()

        asyncio.run(run_with_slow_callback_log(), debug=True)
    else:
        asyncio.run(bench.run())

    unguarded = guards_hold(naota_main)
    measured = bench.report
    if bench.sampler is not None:
        measured['stall_watch'] = bench.sampler.stop()
    full_report = {
        'kind': 't4_adaptive_bench_local_fake_engine',
        'note': (
            'Engine GIẢ (không gọi model), host thật main.app trong tiến trình qua httpx ASGITransport. Thời gian '
            'phía server trên máy local; KHÔNG phải số đo VPS, KHÔNG phải trình duyệt thật.'
        ),
        'date': time.strftime('%Y-%m-%d %H:%M:%S'),
        'machine': _machine_info(),
        'conditions': {
            'fake_delay_s': opts.fake_delay,
            'runs': opts.runs,
            'concurrency': opts.concurrency,
            'pulse_tick_scheduler': 'paused (bench gọi tick trực tiếp)',
            'call_ceiling_env': 'không đặt',
        },
        **measured,
        'real_engine_guard': {
            'unguarded': unguarded,
            'real_engine_build_attempts': len(REAL_ATTEMPTS),
            'note': 'đếm bằng chốt: mỗi lần một đường thử dựng engine thật thì chốt ghi lại rồi ném lỗi',
        },
    }
    if not opts.no_ui:
        full_report['ui_render'] = _run_ui_bench(opts)
    rendered = json.dumps(full_report, ensure_ascii=False, indent=2)
    print(rendered)
    if opts.out:
        target = Path(opts.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered + '\n', encoding='utf-8', newline='\n')
    return full_report


if __name__ == '__main__':
    main_bench()
    raise SystemExit(0)
