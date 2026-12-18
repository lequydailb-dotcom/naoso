"""Background work that Claude Code leaves running is adopted and reported when it ends.

A long video render or edit launched from the chat would finish in silence:
nothing in the chat, nothing on the bell. Claude Code's `claude` process stays
warm between turns, and its Bash tool starts each command in a fresh session, so
the process-group check that the other CLI engines rely on never noticed what was
left behind. The engine now carries an environment mark
(tien_trinh_nen.ENV_MARK). The process sections below recreate the real layout
with real processes.

    python tests/run.py claude_bg_adopt
"""

import os
import subprocess
import sys
import tempfile
import time

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-cbga-')
import asyncio  # noqa: E402

import tien_trinh_nen as T  # noqa: E402
import turn_done_notice as N  # noqa: E402
import warm_pool  # noqa: E402

fails = []


def check(name, cond, extra='') -> None:
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{extra}]' if extra and not cond else ''))
    if not cond:
        fails.append(name)


def read_server(file_name):
    return (SERVER / file_name).read_text(encoding='utf-8')


# Part A: turn_done_notice, the "your long turn is done" bell. Runs everywhere.
os.environ.pop('NAOTA_LONG_TURN_NOTIFY_S', None)
check('a short turn does not ring', not N.should_notify(30, 'hi', 'answer'))
check(
    'a turn of 3 minutes or more rings',
    N.should_notify(200, 'make the video', 'Here is the video'),
)
check('an empty answer never rings', not N.should_notify(900, 'x', '  '))
follow_up_prompt = N.FOLLOWUP_HEAD + ' ffmpeg (4 phút).\nLàm tiếp: ...'
check(
    "a background job's follow-up rings however short",
    N.should_notify(5, follow_up_prompt, 'Done, link below'),
)
os.environ['NAOTA_LONG_TURN_NOTIFY_S'] = '0'
check(
    'NAOTA_LONG_TURN_NOTIFY_S=0 keeps only follow-ups',
    not N.should_notify(5000, 'x', 'y') and N.should_notify(1, N.FOLLOWUP_HEAD, 'y'),
)
os.environ['NAOTA_LONG_TURN_NOTIFY_S'] = 'nonsense'
check('a broken threshold falls back to the default', N.threshold_s() == N.DEFAULT_THRESHOLD_S)
os.environ.pop('NAOTA_LONG_TURN_NOTIFY_S', None)
check('a long answer is cut for the bell', len(N.notice_text('a' * 5000)) <= N.MAX_BODY + 3)

main_src = read_server('main.py')
check(
    'the follow-up turn opens with the shared head',
    'turn_done_notice.FOLLOWUP_HEAD} {what}' in main_src,
)
check(
    'run_turn rings the bell for a long turn',
    'await _bao_luot_dai_xong(conv_sid, brain, turn_tag' in main_src,
)
check('the long-turn push stays quiet on a device showing Naota', 'push_if_away=True' in main_src)
service_worker = (ROOT / 'dashboard' / 'sw.js').read_text(encoding='utf-8')
check(
    'the service worker honours quiet_if_visible',
    'd.quiet_if_visible' in service_worker and 'c.focused' in service_worker,
)


# Part B: warm_pool.detach hands the process over without closing it.
class FakeWarmHandle(warm_pool.Handle):
    kind = 'claude'

    def __init__(self) -> None:
        self.closed = False

    def alive(self):
        return not self.closed

    async def close(self) -> None:
        self.closed = True


async def detach_one_slot():
    os.environ['NAOTA_WARM_BUDGET_MB'] = '4000'
    pool = warm_pool.Pool()
    handle = FakeWarmHandle()
    slot = pool.admit('conv1', 'claude', 'fp', handle)
    was_pooled = pool.peek('conv1') is slot
    pool.detach(slot)
    await asyncio.sleep(0.05)
    del os.environ['NAOTA_WARM_BUDGET_MB']
    return was_pooled, pool.peek('conv1'), handle.closed


was_pooled, slot_after, handle_closed = asyncio.run(detach_one_slot())
check(
    'detach takes the slot out of the pool',
    was_pooled and slot_after is None,
    (was_pooled, slot_after),
)
check('detach does not close the process', handle_closed is False)

# Part C: claude_warm puts the mark into the engine's options, and a warm process
# with tasks still running lingers until they finish.
import claude_warm  # noqa: E402


class EngineOptions:
    def __init__(self) -> None:
        self.env = {'ANTHROPIC_API_KEY': 'k'}


class CountingClaudeClient:
    tag = 'chat:abc:1'

    def __init__(self) -> None:
        self.options_built = 0

    def _options(self):
        self.options_built += 1
        return EngineOptions()


claude_client = CountingClaudeClient()
claude_warm.mark_background(claude_client, 'sess-1')
claude_warm.mark_background(claude_client, 'sess-1')
options = claude_client._options()
if T.POSIX:
    check(
        'the engine starts with the mark in its environment',
        options.env.get(T.ENV_MARK) == 'sess-1',
        options.env,
    )
    check('its own environment is kept', options.env.get('ANTHROPIC_API_KEY') == 'k')
    check('marking twice wraps once', claude_client.options_built == 1)
    check("the turn's tag knows its mark", T._MARKS_BY_TAG.get('chat:abc:1') == ['sess-1'])
    T.bo_tag('chat:abc:1')
    check('bo_tag forgets the mark', 'chat:abc:1' not in T._MARKS_BY_TAG)

from claude_agent_sdk import SystemMessage  # noqa: E402
import claude_sdk_engine as eng  # noqa: E402


class StreamingClient:
    """Yields the given messages, then stays silent for an hour."""

    def __init__(self, messages) -> None:
        self.messages = messages

    async def receive_messages(self):
        for message in self.messages:
            await asyncio.sleep(0.01)
            yield message
        await asyncio.sleep(3600)


class LingeringHandle:
    def __init__(self, messages) -> None:
        self.client = StreamingClient(messages)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


async def linger_with(messages, cap=5.0):
    """Returns (closed, seconds taken) for a process left with one task 't1' running."""
    completion = eng._CompletionWatch(None)
    completion.tasks.add('t1')
    handle = LingeringHandle(messages)
    claude_warm._linger(handle, completion, cap=cap)
    began = time.time()
    while not handle.closed and time.time() - began < cap + 2:
        await asyncio.sleep(0.02)
    return handle.closed, time.time() - began


task_completed = SystemMessage('task_notification', {'task_id': 't1', 'status': 'completed'})
closed, seconds = asyncio.run(linger_with([task_completed]))
check(
    'a lingering process closes once its background task completes',
    closed and seconds < 2,
    seconds,
)
closed, seconds = asyncio.run(linger_with([], cap=0.3))
check('a lingering process closes at its cap', closed and seconds < 2, seconds)
claude_warm_src = read_server('claude_warm.py')
check(
    'a turn that ends with tasks running lingers instead of closing',
    'elif linger and handle.alive():' in claude_warm_src
    and '_linger(handle, completion)' in claude_warm_src,
)

# Part D: the mark is carried by every CLI engine, not only Claude Code.
check(
    "a dashboard turn's mark is its conversation",
    T.mark_for('chat:abc123:9f8e') == 'chat:abc123',
)
check('other tags keep their own mark', T.mark_for('telegram:42') == 'telegram:42')
if T.POSIX:
    marked = T.mark_env({'PATH': '/bin'}, 'chat:conv9:t1')
    check(
        "mark_env adds the conversation's mark and keeps the env",
        marked.get(T.ENV_MARK) == 'chat:conv9' and marked.get('PATH') == '/bin',
    )
    check(
        'mark_env notes the mark for the turn',
        T._MARKS_BY_TAG.get('chat:conv9:t1') == ['chat:conv9'],
    )
    T.bo_tag('chat:conv9:t1')
    check(
        "mark_env with no env starts from the server's",
        T.mark_env(None, 'x:1').get('PATH') == os.environ.get('PATH'),
    )
    T.bo_tag('x:1')

ENGINE_LAUNCH_LINES = [
    ('claude_cli.py', 'env=_mark_env(codex_env('),
    ('codex_steer.py', 'env = cc._mark_env(env, tag)'),
    ('codex_steer.py', 'tien_trinh_nen.note_mark(cli.tag, tien_trinh_nen.mark_for(cli.tag))'),
    ('grok_cli.py', 'env=_mark_env(_grok_env('),
    ('antigravity_cli.py', 'tien_trinh_nen.mark_env(base, self.tag)'),
]
for file_name, launch_line in ENGINE_LAUNCH_LINES:
    check(f'{file_name} starts its engine with the mark', launch_line in read_server(file_name))

if not T.POSIX:
    print('SKIPPED the process tests: Windows has no process groups.')
    if fails:
        raise SystemExit(f'\nFAIL - test_claude_bg_adopt: {len(fails)}')
    print('\nOK - test_claude_bg_adopt')
    sys.exit(0)

WORK_DIR = tempfile.mkdtemp(prefix='naota-cbga-wd-')


def env_with_mark(mark):
    return {**os.environ, T.ENV_MARK: mark}


# Part E1: Claude Code's Bash tool runs `cmd &` in its own session; the shell
# exits and leaves the command orphaned.
bash_tool_shell = subprocess.Popen(
    ['sh', '-c', '(sleep 1.5; echo x > render.mp4) &\nexit 0'],
    cwd=WORK_DIR,
    start_new_session=True,
    env=env_with_mark('conv-A'),
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
bash_tool_shell.wait()
time.sleep(0.2)
check(
    'the orphaned command is found by its mark',
    len(T.groups_left_by_mark('conv-A')) == 1,
    T.groups_left_by_mark('conv-A'),
)
check("another conversation's mark sees nothing", T.groups_left_by_mark('conv-B') == [])
T.note_mark('chat:A:1', 'conv-A')
T.dat_loi_dan('web:A', 'add the audio and send the video')
check('co_nhom_song sees the marked work', T.co_nhom_song('chat:A:1'))
adopted = T.nhan_nuoi_theo_tag('chat:A:1', WORK_DIR, 'web:A')
check('the end of the turn adopts it', len(adopted) == 1, adopted)
check(
    'naota_job op=then is no longer dropped for Claude Code',
    bool(adopted)
    and adopted[0].get('sau_khi_xong') == 'add the audio and send the video'
    and adopted[0].get('noi_tiep'),
)
check('an adopted group is not adopted twice', T.groups_left_by_mark('conv-A') == [])
finished = []
began = time.time()
while not finished and time.time() - began < 8:
    time.sleep(0.3)
    finished = T.kiem_mot_luot()
check(
    'it is reported done when it ends',
    len(finished) == 1 and finished[0]['trang_thai'] == 'xong',
    finished,
)
check(
    'the report lists the new file',
    bool(finished) and any(path.endswith('render.mp4') for path in finished[0]['file_moi']),
)

# A stand-in engine: starts its argv as a child in a new session, keeps it for
# 2.5 s, then terminates it, like an engine owning an MCP server.
ENGINE_SCRIPT = (
    'import subprocess,sys,time\n'
    'p = subprocess.Popen(sys.argv[1:], start_new_session=True)\n'
    'time.sleep(2.5)\n'
    'p.terminate()\n'
)


def start_engine(mark, *child_argv):
    return subprocess.Popen(
        [sys.executable, '-c', ENGINE_SCRIPT, *child_argv], env=env_with_mark(mark)
    )


# Part E2: a child still owned by a live engine (an MCP server, say) is not the
# owner's background work.
mcp_engine = start_engine('conv-C', 'sleep', '30')
time.sleep(0.4)
check(
    'a server child of a live engine is left alone',
    T.groups_left_by_mark('conv-C') == [],
    T.groups_left_by_mark('conv-C'),
)
check(
    "the engine itself (in the server's own group) is left alone",
    all(group != os.getpgrp() for group in T.groups_left_by_mark('conv-C')),
)

# Part E3: the turn ended while Claude Code still had a background task shell;
# that shell is adopted.
task_engine = start_engine('conv-D', 'bash', '-c', 'sleep 1.8; true')
time.sleep(0.4)
check(
    'a background task shell of a live engine is adopted',
    len(T.groups_left_by_mark('conv-D')) == 1,
    T.groups_left_by_mark('conv-D'),
)
mcp_engine.wait()
task_engine.wait()

# Part E4: the report shows the command the model wrote, not Claude Code's
# snapshot-and-eval wrapper around it.
WRAPPER_HEAD = (
    '/bin/bash -c source /root/.claude/shell-snapshots/snapshot-bash-1-x.sh 2>/dev/null || true && '
)
WRAPPER_TAIL = ' < /dev/null && pwd -P >| /tmp/claude-ab12-cwd'


def wrapped(eval_body):
    return WRAPPER_HEAD + "eval '" + eval_body + "'" + WRAPPER_TAIL


unwrap_cases = [
    (
        "Claude Code's shell wrapper is unwrapped in the description",
        'ffmpeg -i in.mp4 -c:v libx264 out.mp4',
        'ffmpeg -i in.mp4 -c:v libx264 out.mp4',
    ),
    # Single quotes inside eval are escaped as '"'"' runs; the report shows them typed.
    (
        'single quotes in a wrapped command are shown as typed',
        "cd /data && python3 - <<'\"'\"'EOF'\"'\"' p='\"'\"'server.py'\"'\"'",
        "cd /data && python3 - <<'EOF' p='server.py'",
    ),
    (
        "the '\\'' quote form is shown as typed too",
        "cat > a.sh <<'\\''EOF'\\''",
        "cat > a.sh <<'EOF'",
    ),
]
for label, eval_body, expected in unwrap_cases:
    described = T.mo_ta_lenh([{'cmd': wrapped(eval_body)}])
    check(label, described == expected, described)

if fails:
    raise SystemExit(f'\nFAIL - test_claude_bg_adopt: {len(fails)}')
print('\nOK - test_claude_bg_adopt')
