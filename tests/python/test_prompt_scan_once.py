"""build_system_prompt walks the skill tree ONCE, and sharing that scan changes nothing.

    python tests/run.py prompt_scan_once     (offline)

Previously _naota_capability_summary called skill_router.list_skills while
_skill_router_block called list_enabled_meta (itself list_skills plus a filter), so every
chat turn walked and parsed the YAML of the whole skill tree twice. Now build_system_prompt
scans once and passes the result down. The danger of such an optimisation is silently
changing the system prompt, so this file pins both sides: it COUNTS the scans, and it
COMPARES the generated text with the old unshared path.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-scanonce-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402
import skill_router  # noqa: E402

_failures = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


# (slug, group, enabled) of the skills in the fake brain.
SKILLS = [
    ('viet-email', 'Nội dung', True),
    ('bao-cao-doanh-thu', 'Bán hàng', True),
    ('skill-tat', 'Vận hành', False),
]


def make_brain_with_skills():
    brain_dir = Path(tempfile.mkdtemp(prefix='naota-scanonce-brain-'))
    skills_dir = brain_dir / 'skills'
    for slug, group, enabled in SKILLS:
        skill_dir = skills_dir / slug if enabled else skills_dir / '.disabled' / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / 'SKILL.md').write_text(
            f'---\nname: {slug}\ndescription: mô tả của {slug}\ngroup: {group}\n---\n\n'
            'Thân skill.\n',
            encoding='utf-8',
        )
    return str(brain_dir)


real_list_skills = skill_router.list_skills


@contextmanager
def replaced_list_skills(replacement):
    """Swap list_skills both in skill_router and in main's reference to it."""
    skill_router.list_skills = replacement
    main.skill_router.list_skills = replacement
    try:
        yield
    finally:
        skill_router.list_skills = real_list_skills
        main.skill_router.list_skills = real_list_skills


brain = make_brain_with_skills()
root = main._brain_root(brain)
expect('brain thử nghiệm được nhận đúng root', root == brain)

scanned = skill_router.list_skills(root)
enabled_count = sum(1 for skill in scanned if skill['enabled'])
expect(f'quét thấy 3 skill ({len(scanned)})', len(scanned) == 3)
expect('2 skill bật, 1 skill tắt', enabled_count == 2 and len(scanned) - enabled_count == 1)

# ---- 1. Passing the scan in produces exactly what scanning internally produces ----
expect(
    '_gather_capabilities: truyền sẵn == tự quét',
    main._gather_capabilities(brain, scanned) == main._gather_capabilities(brain),
)
expect(
    '_naota_capability_summary: truyền sẵn == tự quét',
    main._naota_capability_summary(brain, scanned) == main._naota_capability_summary(brain),
)
expect(
    '_skill_router_block: truyền sẵn == tự quét',
    main._skill_router_block(brain, root, scanned) == main._skill_router_block(brain, root),
)

# ---- 2. skills=None keeps the old path (it must not silently return nothing) ----
expect(
    '_skill_router_block(None) vẫn liệt kê skill bật',
    'viet-email' in main._skill_router_block(brain, root, None),
)
expect(
    '_skill_router_block chỉ liệt kê skill BẬT, không kèm skill tắt',
    'skill-tat' not in main._skill_router_block(brain, root, scanned),
)

# ---- 3. Counted for real: one scan per build_system_prompt ----
scan_calls = 0


def counting_list_skills(skill_root, lang=''):
    # `lang` is required: build_system_prompt scans in the turn's language (skill
    # descriptions are translated). A stub without it would raise TypeError, which
    # build_system_prompt swallows to protect the prompt, so the breakage would surface in
    # the content comparison below rather than here.
    global scan_calls
    scan_calls += 1
    return real_list_skills(skill_root, lang)


with replaced_list_skills(counting_list_skills):
    shared_prompt = main.build_system_prompt(brain)

expect(f'build_system_prompt quét cây skill đúng 1 lần (đếm được {scan_calls})', scan_calls == 1)

# ---- 4. The prompt text equals the unshared path ----
# Rebuild the two relevant blocks the old way and look for them in the new prompt.
old_path_blocks = main._naota_capability_summary(brain) + main._skill_router_block(brain, root)
expect(
    'hai khối năng lực + router có mặt nguyên vẹn trong system prompt',
    old_path_blocks and old_path_blocks in shared_prompt,
)


# ---- 5. A failing scan must not break the whole prompt ----
def failing_list_skills(_root):
    raise RuntimeError('giả lập ổ đĩa lỗi')


with replaced_list_skills(failing_list_skills):
    degraded_prompt = main.build_system_prompt(brain)

expect(
    'quét skill nổ lỗi thì build_system_prompt vẫn trả prompt, không ném ra ngoài',
    isinstance(degraded_prompt, str) and len(degraded_prompt) > 100,
)
expect(
    'prompt lúc lỗi vẫn còn khối LỚP AGENTIC (chỉ mất phần skill)',
    'LỚP AGENTIC' in degraded_prompt,
)

print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
