"""A skill loaded with naota_use_skill reaches an API engine whole, not head+tail.

    python tests/python/test_skill_result_whole.py      (no network)

API engines cut a tool result at 8,000 characters and kept its head and tail. naota-builder is about 17,000
characters, so its Loop and Plugin templates sat in the dropped middle while the model believed it had the skill.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-skill-whole-'))

import engine  # noqa: E402

fails = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'\n     {str(detail)[:400]}'))
    if not cond:
        fails.append(name)


builder = (ROOT / '.claude/skills/naota-builder/SKILL.md').read_text(encoding='utf-8')
check(
    'naota-builder is longer than the old 8,000 cut (the case this guards)',
    len(builder) > 8000,
    len(builder),
)

seen = engine._clip_tool_result(builder, ten='naota_use_skill')
check('a direct naota_use_skill result is not cut', seen == builder)

seen = engine._result_text_for_model(builder, 'naota_use_skill', {'name': 'naota-builder'}, None)
check("the model's text for a skill load is the whole skill", seen == builder)

seen = engine._result_text_for_model(
    builder, 'naota_run_tool', {'name': 'naota_use_skill', 'args': {'name': 'naota-builder'}}, None
)
check('a skill loaded through the lazy route is not cut either', seen == builder)

huge = 'x' * 150_000
check(
    'a runaway skill result still has a ceiling',
    len(engine._clip_tool_result(huge, ten='naota_use_skill')) < engine.WHOLE_RESULT_MAX + 200,
)

check(
    'a connection result keeps its 8,000 cut',
    len(engine._result_text_for_model('y' * 20_000, 'pos_list_orders', {}, None)) < 9_000,
)
check(
    'a lazy-route connection result keeps its 8,000 cut',
    len(
        engine._result_text_for_model(
            'y' * 20_000, 'naota_run_tool', {'name': 'pos_list_orders'}, None
        )
    )
    < 9_000,
)
check(
    'a lazy-route call with no name keeps the 8,000 cut',
    len(engine._result_text_for_model('y' * 20_000, 'naota_run_tool', {}, None)) < 9_000,
)
check('the old default cut is unchanged', len(engine._clip_tool_result('z' * 20_000)) < 9_000)

src = (ROOT / 'server/engine.py').read_text(encoding='utf-8')
check(
    'the adapted rule names its source',
    'Adapted from Hermes Agent (MIT, Nous Research): tools/results.py' in src,
)
check(
    'no em dash in this test',
    chr(0x2014)
    not in (ROOT / 'tests/python/test_skill_result_whole.py').read_text(encoding='utf-8'),
)

print(f"\n{'ALL OK' if not fails else str(len(fails)) + ' FAIL'}")
sys.exit(1 if fails else 0)
