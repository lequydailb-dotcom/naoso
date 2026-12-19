"""The opt-in `ambient_mcp` loop flag (brings the claude.ai connectors back to background loops).

    python tests/run.py loop_ambient

Needs NO Claude CLI, SDK or sign-in; only plain logic is exercised:
- _norm_loop reads ambient_mcp (True / "true" / missing / False).
- save_loop round trip: ON writes 'ambient_mcp: true' and reads back True; OFF writes NO line
  and reads back False.
- _make_cli takes the right branch: ambient_mcp=true (suggest/auto) is NOT gated
  (allowed_tools=None), hard-blocks Bash/Web/Task and calls apply_mcp with the right mode; an
  ordinary loop is gated (allowed_tools set); for_verify is ALWAYS gated even with ambient_mcp,
  because the verification step has to stay safe.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-looptest-'))

import self_improve

_fails = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _fails.append(label)


BRAIN_ROOT = tempfile.mkdtemp(prefix='naota-loopbrain-')
LOOPS_DIR = Path(BRAIN_ROOT) / 'Naota' / 'loops'
modes_applied = []  # the mode of every apply_mcp call


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def record_apply_mcp(cli, mode='full', brain=None):
    # brain=None matches the real _apply_mcp (main.py) now that self_improve._make_cli passes
    # brain=brain explicitly (debt 1, final-fix-gd2). The old stub lacked it, so the real call
    # site raised TypeError, fell into its except TypeError branch, and lost 'mode' with it.
    modes_applied.append(mode)
    cli.mcp_config = 'STUB_HUB'
    return cli


feature = self_improve.LoopFeature(
    self_improve.LoopDeps(
        build_system_prompt=lambda brain: 'SYS',
        brain_root=lambda brain: BRAIN_ROOT,
        aux_model=lambda: None,
        atomic_write_text=write_file,
        project_root=Path('.'),
        state_dir=Path(os.environ['NAOTA_STATE_DIR']),
        safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep'],
        readonly_tools=['Read', 'Glob', 'Grep', 'LS'],
        apply_mcp=record_apply_mcp,
        mcp_allow_patterns=lambda: ['mcp__naota'],
    )
)


# == Reading the flag ==
def normalised_flag(extra):
    return feature._norm_loop({'name': 'L', **extra}, 'b', 'l')['ambient_mcp']


check('norm: ambient_mcp True → True', normalised_flag({'ambient_mcp': True}) is True)
check("norm: ambient_mcp 'true' → True", normalised_flag({'ambient_mcp': 'true'}) is True)
check('norm: absent → False', normalised_flag({}) is False)
check('norm: False → False', normalised_flag({'ambient_mcp': False}) is False)


# == Saving and reading back ==
def save_and_reload(slug, name, body, **extra):
    feature.save_loop(
        'brain', {'name': name, 'slug': slug, 'mode': 'suggest', 'body': body, **extra}
    )
    loaded = feature.get_loop('brain', slug)
    raw = (LOOPS_DIR / f'{slug}.md').read_text(encoding='utf-8')
    return loaded, raw


loaded, raw = save_and_reload(
    'loop-ambient', 'Loop Ambient', 'đọc gmail mỗi vòng', ambient_mcp=True
)
check('save: ON reads back True', bool(loaded) and loaded['ambient_mcp'] is True)
check('save: the ON file has the line ambient_mcp: true', 'ambient_mcp: true' in raw)

loaded, raw = save_and_reload('loop-thuong', 'Loop Thuong', 'việc thường')
check('save: the default reads back False', bool(loaded) and loaded['ambient_mcp'] is False)
check('save: the default file has NO ambient_mcp line', 'ambient_mcp' not in raw)


# == Building the CLI ==
def build_cli(overrides, for_verify=False):
    modes_applied.clear()
    loop = {
        'mode': 'suggest',
        'tools_profile': 'vault-safe',
        'ambient_mcp': False,
        'goal': 'business',
    }
    loop.update(overrides)
    return feature._make_cli(loop, cwd=BRAIN_ROOT, sysprompt='SYS', for_verify=for_verify)


ordinary = build_cli({'mode': 'suggest'})
check(
    'make: an ordinary loop is gated (allowed_tools not None)', ordinary.allowed_tools is not None
)

ambient_suggest = build_cli({'mode': 'suggest', 'ambient_mcp': True})
check(
    'make: ambient suggest → allowed_tools None (non-gated)', ambient_suggest.allowed_tools is None
)
check(
    'make: ambient suggest hard-blocks Bash/Web/Task',
    {'Bash', 'WebFetch', 'WebSearch', 'Task'}.issubset(set(ambient_suggest.disallowed_tools or [])),
)
check("make: ambient suggest → apply_mcp mode='suggest'", modes_applied == ['suggest'])

ambient_auto = build_cli({'mode': 'auto', 'ambient_mcp': True})
check('make: ambient auto → allowed_tools None', ambient_auto.allowed_tools is None)
check("make: ambient auto → apply_mcp mode='auto'", modes_applied == ['auto'])

verifier = build_cli({'mode': 'auto', 'ambient_mcp': True}, for_verify=True)
check('make: ambient + for_verify is still gated (safe)', verifier.allowed_tools is not None)


if _fails:
    print(f'\nFAIL - test_loop_ambient: {len(_fails)} lỗi: {_fails}')
    sys.exit(1)
print('\nOK - test_loop_ambient: tất cả pass')
