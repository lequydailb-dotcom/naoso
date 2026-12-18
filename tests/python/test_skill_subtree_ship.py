"""A SYSTEM skill ships its whole folder, not just SKILL.md. Run by hand or in CI:

    python tests/python/test_skill_subtree_ship.py

No pytest, no network.

Why this exists (a real bug that cost a whole skill): `html-to-webcake` came with `tools/*.js`
and its body told the agent to run them, but `_system_items()` only read each skill's
`SKILL.md`, so the extra files never reached any brain. The skill was broken in every brain
from the day it shipped and was later dropped from the system set instead of fixed. This test
pins the correct behaviour so that cannot happen again.

Five points:
  1. `_system_items()` lists a system skill's extra files, not only SKILL.md.
  2. `sync_brain()` really writes those files into the brain, keeping the folder layout.
  3. The manifest key for SKILL.md keeps its old shape `skills/<slug>`. Changing it would make
     every running brain think the entry is new, stamp untouched files as user-modified, and
     silently stop updating the system skill.
  4. For a DISABLED skill (.disabled) the extra files land inside .disabled too, instead of
     appearing outside it and switching the skill back on.
  5. An extra file the user EDITED is kept, not overwritten by the app's copy.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import json
import os
import shutil
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-subtree-'))

import system_sync  # noqa: E402

_fails = []

SLUG = 'demo-skill'
SKILL_TEXT = '---\nname: Demo\ndescription: demo\n---\nThan skill\n'
# Files of the fake system skill, relative to its folder.
EXTRA_FILES = {
    'tools/run.js': "console.log('v1');\n",
    'tools/lib.js': 'module.exports = 1;\n',
    'examples/in.html': '<p>hi</p>\n',
}


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def read(path):
    return path.read_text(encoding='utf-8')


def build_system_source(workdir):
    """A fake system skill tree, independent of the skills this repo really ships."""
    source = workdir / 'sysskills'
    skill_dir = source / SLUG
    write(skill_dir / 'SKILL.md', SKILL_TEXT)
    for relative, text in EXTRA_FILES.items():
        write(skill_dir / relative, text)
    return source


def point_system_sync_at(source, workdir):
    system_sync.SYSTEM_SKILLS_DIR = source
    system_sync.SYSTEM_LOOPS_DIR = workdir / 'noloops'
    system_sync._SKILL_SLUGS_CACHE = None


def main():
    from pathlib import Path

    workdir = Path(tempfile.mkdtemp(prefix='naota-subtree-run-'))
    try:
        source = build_system_source(workdir)
        source_skill = source / SLUG
        point_system_sync_at(source, workdir)

        # 1. Listing
        items = system_sync._system_items()
        listed_keys = {item[0] for item in items}
        expected_keys = {f'skills/{SLUG}'} | {f'skills/{SLUG}/{rel}' for rel in EXTRA_FILES}
        check('1. liet ke ca SKILL.md lan file con', listed_keys == expected_keys)
        check(
            '1b. moi item co du 5 truong (key, kind, slug, noi dung, duong dan con)',
            all(len(item) == 5 for item in items),
        )

        # 2 and 3. Install into an empty brain
        brain = workdir / 'brain1'
        brain.mkdir()
        system_sync._SYNCED_ROOTS.clear()
        first_sync = system_sync.sync_brain(brain)
        installed = brain / 'skills' / SLUG
        check('2. SKILL.md duoc cai', (installed / 'SKILL.md').is_file())
        check('2b. tools/run.js duoc cai', (installed / 'tools' / 'run.js').is_file())
        check('2c. tools/lib.js duoc cai', (installed / 'tools' / 'lib.js').is_file())
        check('2d. examples/in.html duoc cai', (installed / 'examples' / 'in.html').is_file())
        check(
            '2e. noi dung file con dung',
            read(installed / 'tools' / 'run.js').strip() == "console.log('v1');",
        )
        check('2f. bao cao installed du 4 muc', len(first_sync['installed']) == 4)

        manifest = json.loads(read(brain / '.naota' / 'system-manifest.json'))
        manifest_keys = manifest['files']
        check(
            "3. khoa manifest cua SKILL.md GIU nguyen dang cu 'skills/<slug>'",
            f'skills/{SLUG}' in manifest_keys and f'skills/{SLUG}/SKILL.md' not in manifest_keys,
        )
        check('3b. file con co khoa rieng', f'skills/{SLUG}/tools/run.js' in manifest_keys)

        # A repeat sync is idempotent and installs nothing.
        repeat_sync = system_sync.sync_brain(brain)
        check(
            '3c. chay lai khong cai lai gi',
            not repeat_sync['installed'] and not repeat_sync['updated'],
        )

        # A new app version updates an untouched extra file.
        write(source_skill / 'tools' / 'run.js', "console.log('v2');\n")
        upgrade_sync = system_sync.sync_brain(brain)
        check(
            '3d. file con chua bi sua thi duoc cap nhat theo app',
            f'skills/{SLUG}/tools/run.js' in upgrade_sync['updated']
            and 'v2' in read(installed / 'tools' / 'run.js'),
        )

        # 5. A user-edited extra file is kept.
        write(installed / 'tools' / 'lib.js', "module.exports = 'CUA USER';\n")
        write(source_skill / 'tools' / 'lib.js', 'module.exports = 2;\n')
        edited_sync = system_sync.sync_brain(brain)
        check(
            '5. file con user da sua thi KHONG bi ghi de',
            'CUA USER' in read(installed / 'tools' / 'lib.js')
            and f'skills/{SLUG}/tools/lib.js' in edited_sync['kept_user'],
        )

        # 4. A disabled skill keeps its extra files inside .disabled.
        disabled_brain = workdir / 'brain2'
        disabled_skill = disabled_brain / 'skills' / '.disabled' / SLUG
        write(disabled_skill / 'SKILL.md', SKILL_TEXT)
        system_sync.sync_brain(disabled_brain)
        check(
            '4. skill TAT: file con vao .disabled', (disabled_skill / 'tools' / 'run.js').is_file()
        )
        check(
            '4b. skill TAT: KHONG tao cay bat song song',
            not (disabled_brain / 'skills' / SLUG).exists(),
        )

        # The .claude/skills mirror carries the extra files along.
        system_sync.mirror_skills(brain)
        mirrored = brain / '.claude' / 'skills' / SLUG
        check(
            '6. mirror sang .claude/skills mang ca cay con',
            (mirrored / 'SKILL.md').is_file() and (mirrored / 'tools' / 'run.js').is_file(),
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print()
    if _fails:
        print(f'{len(_fails)} test FAIL: ' + ', '.join(_fails))
        sys.exit(1)
    print('Tat ca test PASS')


if __name__ == '__main__':
    main()
