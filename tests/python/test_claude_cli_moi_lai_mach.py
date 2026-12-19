"""Claude Code must rebuild its context from SQLite WHENEVER its thread is empty,
not only after a deliberate thread rotation.

    python tests/run.py moi_lai_mach

The real bug, as reported: in the middle of a conversation Naota suddenly asked
"bạn muốn so sánh cái gì?" as if nothing had been said before. The cause: the
anthropic-cli branch only called bootstrap_prompt when `_cli_xoay_mach` was set
(a deliberate rotation after crossing the token threshold), yet the thread can
also be empty in THREE other cases:

  1. The fast path, right after answering, clears the thread link
     (set_cli_session_id(conv_sid, "")) and TRUSTS that the next turn will rebuild
     from SQLite. The comment there says so, but the Claude Code branch never did.
  2. The previous turn broke off before its `final` event, so no session id was
     saved.
  3. An update or restart made the CLI's old rollout disappear.

Codex (9063) and Gemini (8914) both rebuild "when there is no thread"; Claude
Code was the only branch keyed on "just rotated". This test pins the STRUCTURE:
the anthropic-cli bootstrap condition must be "thread is empty", which covers all
three cases at once.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import re
import sys

_failed_names = []


def check(name, cond, detail='') -> None:
    note = ('  [' + str(detail) + ']') if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _failed_names.append(name)


main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')

lane_start = main_src.find('PROVIDER anthropic-cli')
check('the anthropic-cli branch is found', lane_start > 0)
# The region stops where the lane defines its engine call, just after the
# rebuild code. It used to be a fixed 6000 characters, then 7000 (when three
# lines of skill suggestions were added), and broke every time a line was added
# near the top of the lane.
lane_end = main_src.find('run.started = time.time()', lane_start)
check('the end of the rebuild region is found (the first claude call)', lane_end > lane_start)
lane = main_src[lane_start:lane_end]

empty_thread_gate_at = lane.find('if not cli.session_id:')
bootstrap_at = lane.find('compaction.bootstrap_prompt')
check(
    'CANARY: bootstrap runs when the THREAD IS EMPTY (if not cli.session_id), not only after a rotation',
    0 < empty_thread_gate_at < bootstrap_at,
)
rotation_only_gate = r'if _cli_xoay_mach:\s*\n(\s+#[^\n]*\n)*\s+_cli_raw'
check(
    'bootstrap is no longer gated on _cli_xoay_mach',
    not re.search(rotation_only_gate, lane),
)
check(
    'a rotation sets cli.session_id = None (so it falls into the empty-thread gate)',
    'await _claude_check_thread(t)' in lane
    and 'cli.session_id = None' in main_src[main_src.index('async def _claude_check_thread(') : lane_start],
)

# The rebuild must leave out the current message ([:-1]) and bring the compact
# summary along if there is one. History is read in a worker thread
# (performance stage 3); [:-1] still drops the current message.
check(
    'the rebuilt transcript leaves out the current user message',
    'await t.saved_history()' in lane
    and 'for m in stored[:-1]' in main_src[main_src.index('async def saved_history(') :][:600],
)
check(
    'the compact_summary is carried into the rebuild',
    'summary=t.row.get("compact_summary")' in lane,
)

check(
    'Codex still rebuilds when it has no thread',
    re.search(
        r'current if thread else compaction\.bootstrap_prompt\(history, current, summary=summary\)', main_src
    ),
)
check(
    'Grok still rebuilds when it has no thread',
    re.search(
        r'current if thread else compaction\.bootstrap_prompt\(\s*history, current, summary=t\.row', main_src
    ),
)

# With the new gate, bootstrap_prompt also runs on the very first turn of a NEW
# session, so returning the prompt untouched for an empty history is now a hot
# path: if it broke, every new session would break.
sys.path.insert(0, str(ROOT / 'server'))
import compaction  # noqa: E402

check(
    'bootstrap_prompt([]) returns the prompt as is (no stray header on a new session)',
    compaction.bootstrap_prompt([], 'câu hỏi đầu tiên') == 'câu hỏi đầu tiên',
)
earlier_turn = [
    {'role': 'user', 'content': 'giá systeme.io?'},
    {'role': 'assistant', 'content': 'gói unlimited 97 đô một tháng'},
]
rebuilt = compaction.bootstrap_prompt(earlier_turn, 'ok tra và so sánh giúp anh nhé')
check(
    'the rebuild carries both sides of the earlier turn',
    'giá systeme.io?' in rebuilt and '97 đô' in rebuilt,
)
check(
    'the current request comes last, word for word',
    rebuilt.endswith('ok tra và so sánh giúp anh nhé'),
)

print()
if _failed_names:
    print(f'{len(_failed_names)} test HỎNG: ' + ', '.join(_failed_names))
    sys.exit(1)
print('Tất cả test moi_lai_mach đã qua.')
