"""Regression: each loop round must be able to see the rounds before it.

A Suggest loop told to "suggest exactly 1 new wiki page, never repeat an
earlier round" proposed the same page twice, one minute apart, and even wrote
that it had found no trace of earlier rounds. Every round starts a fresh
session, and its prompt held nothing from the loop's own log. The next round's
prompt now ends with a size-limited tail of that loop's Naota/loop-log/ entries.

Runs without the Claude CLI, the SDK or any network: the engine is a stand-in
that keeps the prompts it is given.

    python tests/python/test_loop_previous_rounds.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import shutil
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-prevrounds-'))

import self_improve  # noqa: E402

failed_labels = []


def verify(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-prevrounds-brain-'))
WIKI_LOOP = 'goi-y-wiki'
OTHER_LOOP = 'loop-khac'

# What the fake engine saw, and what it will answer next (in order).
seen_prompts = []
queued_answers = []


def _write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


class RecordingCli:
    max_wall_s = 0

    def is_available(self):
        return True

    async def query(self, prompt):
        seen_prompts.append(prompt)
        yield {'type': 'final', 'content': queued_answers.pop(0) if queued_answers else ''}


def write_loop_file(slug, body):
    loops_dir = BRAIN_DIR / 'Naota' / 'loops'
    loops_dir.mkdir(parents=True, exist_ok=True)
    frontmatter = f'---\nname: {slug}\ngoal: custom\nmode: suggest\nenabled: false\n---\n'
    (loops_dir / f'{slug}.md').write_text(frontmatter + body + '\n', encoding='utf-8')


def run_round(slug, answer):
    """Queue the engine's answer, run one manual cycle, return (result, prompt it saw)."""
    queued_answers.append(answer)
    result = asyncio.run(loops.run_cycle('brain', slug, 'manual'))
    return result, seen_prompts[-1]


loops = self_improve.LoopFeature(
    self_improve.LoopDeps(
        build_system_prompt=lambda brain: 'SYS',
        brain_root=lambda brain: str(BRAIN_DIR),
        aux_model=lambda: None,
        atomic_write_text=_write_file,
        project_root=Path('.'),
        state_dir=Path(os.environ['NAOTA_STATE_DIR']),
        safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep'],
        readonly_tools=['Read', 'Glob', 'Grep', 'LS'],
    )
)
loops._make_cli = lambda *a, **k: RecordingCli()

write_loop_file(
    WIKI_LOOP, 'Đề xuất đúng 1 trang wiki mới, không lặp lại đề xuất của các vòng trước.'
)
write_loop_file(OTHER_LOOP, 'Việc khác.')

# Round 1: nothing came before it.
first_result, first_prompt = run_round(WIKI_LOOP, "Đề xuất: trang 'Quy định Khối Thực thi'.")
verify('round 1 ran', first_result.get('ok'))
verify(
    'round 1 prompt says there is no earlier round',
    'NHẬT KÝ CÁC VÒNG TRƯỚC' in first_prompt and 'vòng đầu tiên' in first_prompt,
)

# A different loop runs in between; its output must never leak across.
run_round(OTHER_LOOP, "Đề xuất của loop khác: trang 'Bí mật'.")

# Round 2 sees round 1 only.
second_result, second_prompt = run_round(WIKI_LOOP, "Đề xuất: trang 'Quy trình duyệt chi'.")
verify('round 2 ran', second_result.get('ok'))
verify("round 2 prompt carries round 1's suggestion", 'Quy định Khối Thực thi' in second_prompt)
verify(
    'round 2 prompt tells the model not to repeat it', 'KHÔNG đề xuất hay làm lại' in second_prompt
)
verify("round 2 prompt has no other loop's result", 'Bí mật' not in second_prompt)
verify('round 2 prompt does not carry its own answer', 'Quy trình duyệt chi' not in second_prompt)

# Round 3 sees both, newest first.
_, third_prompt = run_round(WIKI_LOOP, "Đề xuất: trang 'Mẫu biên bản'.")
verify(
    'round 3 sees both earlier rounds',
    'Quy định Khối Thực thi' in third_prompt and 'Quy trình duyệt chi' in third_prompt,
)
verify(
    'round 3 lists the newest round first',
    third_prompt.index('Quy trình duyệt chi') < third_prompt.index('Quy định Khối Thực thi'),
)

# One failed round (an empty answer is logged as "Lỗi: ..."), then many long ones.
run_round(WIKI_LOOP, '')
for number in range(8):
    run_round(WIKI_LOOP, f'Đề xuất số {number}: ' + ('x' * 3000))

tail = loops._previous_rounds_block('brain', WIKI_LOOP)
verify('tail is bounded in size', len(tail) <= self_improve.PREV_ROUNDS_TOTAL_CHARS + 400)
verify(
    'tail keeps at most PREV_ROUNDS_MAX rounds',
    tail.count('### Vòng ') <= self_improve.PREV_ROUNDS_MAX,
)
verify('each round is cut short', '[...]' in tail and 'x' * 700 not in tail)
verify('failed rounds are left out', 'Lỗi:' not in tail)
verify('newest round is in the tail', 'Đề xuất số 7' in tail)

# With the log folder gone, the loop's saved state still supplies the last summary.
shutil.rmtree(BRAIN_DIR / 'Naota' / 'loop-log')
fallback_tail = loops._previous_rounds_block('brain', WIKI_LOOP)
verify("without a log, the state's last summary is used", 'Đề xuất số 7' in fallback_tail)

EM_DASH = '\u2014'
EN_DASH = '\u2013'
verify(
    'no em or en dash in the added prompt text',
    EM_DASH not in second_prompt and EN_DASH not in second_prompt and EM_DASH not in fallback_tail,
)

if failed_labels:
    raise SystemExit(f'{len(failed_labels)} check(s) failed')
print('all ok')
