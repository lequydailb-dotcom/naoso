"""Regression: a loop with NO 'goal:' in its frontmatter defaults to 'custom' (run the
file's body), NOT to 'business' (read MCP numbers and ignore the body).

The real failure: the loop "Nhắc uống thuốc - kiểm tra xác nhận" had no goal:
line, and _norm_loop quietly set goal='business'. _build_prompt therefore
skipped the "remind to take medicine" body and went off reading the POS and
analysing sales instead. The naota_schedule plugin and the web form both
already defaulted to 'custom'; only the parser in self_improve._norm_loop
disagreed. This test pins the parser to the same 'custom' default.

By hand or in CI:

    python tests/run.py loop_goal_default

Needs no Claude CLI, SDK or network: only the plain logic of _norm_loop and
_build_prompt is exercised.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-goaltest-'))

import self_improve  # noqa: E402

failed_labels = []


def verify(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


BRAIN_DIR = tempfile.mkdtemp(prefix='naota-goalbrain-')
BUSINESS_MARKER = 'CẢI THIỆN CHỈ SỐ KINH DOANH'
MEDICINE_BODY = 'Nhắc anh uống thuốc và kiểm tra đã xác nhận uống chưa.'


def _write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


loops = self_improve.LoopFeature(
    self_improve.LoopDeps(
        build_system_prompt=lambda brain: 'SYS',
        brain_root=lambda brain: BRAIN_DIR,
        aux_model=lambda: None,
        atomic_write_text=_write_file,
        project_root=Path('.'),
        state_dir=Path(os.environ['NAOTA_STATE_DIR']),
        safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep'],
        readonly_tools=['Read', 'Glob', 'Grep', 'LS'],
    )
)


def normalized_goal(frontmatter):
    return loops._norm_loop(frontmatter, MEDICINE_BODY, 'l')['goal']


# How _norm_loop fills in the goal -----------------------------------------
# (label, frontmatter, expected goal)
GOAL_CASES = [
    ("missing goal -> 'custom' (NOT 'business')", {'name': 'L'}, 'custom'),
    ("empty goal -> 'custom'", {'name': 'L', 'goal': ''}, 'custom'),
    ("goal None -> 'custom'", {'name': 'L', 'goal': None}, 'custom'),
    ("an EXPLICIT 'business' stays 'business'", {'name': 'L', 'goal': 'business'}, 'business'),
    ("unknown goal -> 'custom'", {'name': 'L', 'goal': 'linhtinh'}, 'custom'),
]
for label, frontmatter, expected in GOAL_CASES:
    verify(f'norm: {label}', normalized_goal(frontmatter) == expected)


# What _build_prompt makes of it --------------------------------------------
def build_prompt(frontmatter, slug):
    loop = loops._norm_loop(frontmatter, MEDICINE_BODY, slug)
    return asyncio.run(loops._build_prompt(loop))


medicine_prompt, medicine_skip = build_prompt({'name': 'Nhắc uống thuốc'}, 'nhac-uong-thuoc')
verify("build: a loop without goal is NOT skipped for 'no numbers yet'", medicine_skip == '')
verify(
    'build: the prompt CONTAINS the file body (medicine reminder)', MEDICINE_BODY in medicine_prompt
)
verify('build: the prompt has NO business marker', BUSINESS_MARKER not in medicine_prompt)

# Control case: proves the marker check above can actually fail.
business_prompt, _business_skip = build_prompt({'name': 'KD', 'goal': 'business'}, 'kd')
verify(
    "build (control): an explicit goal='business' puts the business marker in the prompt",
    BUSINESS_MARKER in business_prompt,
)


if failed_labels:
    print(f'\nFAIL - test_loop_goal_default: {len(failed_labels)} lỗi: {failed_labels}')
    sys.exit(1)
print('\nOK - test_loop_goal_default: tất cả pass')
