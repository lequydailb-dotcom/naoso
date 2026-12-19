"""Every file under a SYSTEM skill folder reaches the brain, not only SKILL.md.

    python tests/python/test_skill_subtree_ship.py

Plain script: no pytest, no network.

Background: `html-to-webcake` shipped helper scripts under `tools/` and told the agent to run
them, yet `_system_items()` read nothing but SKILL.md. The helpers never landed in any brain, the
skill was dead on arrival everywhere, and in the end it was pulled from the system set rather than
repaired. This file guards against a repeat.

What is checked:
  1. `_system_items()` returns the extra files of a system skill as well as SKILL.md.
  2. `sync_brain()` writes those files into the brain under the same sub-folders.
  3. SKILL.md keeps its historical manifest key `skills/<slug>`. A new key would make live brains
     see a fresh entry, mark untouched files as edited by the user and quietly freeze the skill.
  4. When the skill sits in `.disabled`, its extra files go there too; landing outside would turn
     the skill back on.
  5. An extra file the user has changed survives; the app copy does not replace it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-subtree-'))

import system_sync  # noqa: E402

problems = []

SLUG = 'demo-skill'
SKILL_TEXT = '---\nname: Demo\ndescription: demo\n---\nThan skill\n'
# Helper files of the pretend system skill, keyed by their path inside the skill folder.
EXTRA_FILES = {
    'tools/run.js': "console.log('v1');\n",
    'tools/lib.js': 'module.exports = 1;\n',
    'examples/in.html': '<p>hi</p>\n',
}
BASE_KEY = f'skills/{SLUG}'


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        problems.append(label)


def put(target, content):
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding='utf-8')


def text_of(target):
    return target.read_text(encoding='utf-8')


def fake_system_tree(scratch):
    """Lay out a pretend system skill so the test does not depend on what the repo ships."""
    tree = scratch / 'sysskills'
    put(tree / SLUG / 'SKILL.md', SKILL_TEXT)
    for inner, content in EXTRA_FILES.items():
        put(tree / SLUG / inner, content)
    return tree


def aim_sync(tree, scratch):
    system_sync.SYSTEM_SKILLS_DIR = tree
    system_sync.SYSTEM_LOOPS_DIR = scratch / 'noloops'
    system_sync._SKILL_SLUGS_CACHE = None


def run_checks(scratch):
    tree = fake_system_tree(scratch)
    shipped = tree / SLUG
    aim_sync(tree, scratch)

    # Point 1: what the system side offers.
    offered = system_sync._system_items()
    wanted = {BASE_KEY, *(f'{BASE_KEY}/{inner}' for inner in EXTRA_FILES)}
    check('1. liet ke ca SKILL.md lan file con', {entry[0] for entry in offered} == wanted)
    five_fields = all(len(entry) == 5 for entry in offered)
    check('1b. moi item co du 5 truong (key, kind, slug, noi dung, duong dan con)', five_fields)

    # Points 2 and 3: a first sync into an empty brain.
    brain = scratch / 'brain1'
    brain.mkdir()
    system_sync._SYNCED_ROOTS.clear()
    result = system_sync.sync_brain(brain)
    landed = brain / 'skills' / SLUG
    for label, inner in (
        ('2. SKILL.md duoc cai', 'SKILL.md'),
        ('2b. tools/run.js duoc cai', 'tools/run.js'),
        ('2c. tools/lib.js duoc cai', 'tools/lib.js'),
        ('2d. examples/in.html duoc cai', 'examples/in.html'),
    ):
        check(label, landed.joinpath(*inner.split('/')).is_file())
    runner = landed / 'tools' / 'run.js'
    check('2e. noi dung file con dung', text_of(runner).strip() == "console.log('v1');")
    check('2f. bao cao installed du 4 muc', len(result['installed']) == 4)

    recorded = json.loads(text_of(brain / '.naota' / 'system-manifest.json'))['files']
    old_shape = BASE_KEY in recorded and f'{BASE_KEY}/SKILL.md' not in recorded
    check("3. khoa manifest cua SKILL.md GIU nguyen dang cu 'skills/<slug>'", old_shape)
    check('3b. file con co khoa rieng', f'{BASE_KEY}/tools/run.js' in recorded)

    # Syncing again with nothing changed must be a no-op.
    result = system_sync.sync_brain(brain)
    check('3c. chay lai khong cai lai gi', not (result['installed'] or result['updated']))

    # A newer app copy replaces a helper the user never touched.
    put(shipped / 'tools' / 'run.js', "console.log('v2');\n")
    result = system_sync.sync_brain(brain)
    refreshed = f'{BASE_KEY}/tools/run.js' in result['updated'] and 'v2' in text_of(runner)
    check('3d. file con chua bi sua thi duoc cap nhat theo app', refreshed)

    # Point 5: the user's own edit wins over the app copy.
    library = landed / 'tools' / 'lib.js'
    put(library, "module.exports = 'CUA USER';\n")
    put(shipped / 'tools' / 'lib.js', 'module.exports = 2;\n')
    result = system_sync.sync_brain(brain)
    kept = 'CUA USER' in text_of(library) and f'{BASE_KEY}/tools/lib.js' in result['kept_user']
    check('5. file con user da sua thi KHONG bi ghi de', kept)

    # Point 4: a switched-off skill gets its helpers inside .disabled only.
    off_brain = scratch / 'brain2'
    parked = off_brain / 'skills' / '.disabled' / SLUG
    put(parked / 'SKILL.md', SKILL_TEXT)
    system_sync.sync_brain(off_brain)
    check('4. skill TAT: file con vao .disabled', (parked / 'tools' / 'run.js').is_file())
    check('4b. skill TAT: KHONG tao cay bat song song', not (off_brain / 'skills' / SLUG).exists())

    # The copy under .claude/skills brings the helpers with it.
    system_sync.mirror_skills(brain)
    copy = brain / '.claude' / 'skills' / SLUG
    both = (copy / 'SKILL.md').is_file() and (copy / 'tools' / 'run.js').is_file()
    check('6. mirror sang .claude/skills mang ca cay con', both)


def main():
    """Run every check in a throwaway folder; the return value is the process exit code."""
    with tempfile.TemporaryDirectory(
        prefix='naota-subtree-run-', ignore_cleanup_errors=True
    ) as tmp:
        run_checks(Path(tmp))
    if problems:
        print(f'\n{len(problems)} test FAIL: ' + ', '.join(problems))
        return 1
    print('\nTat ca test PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
