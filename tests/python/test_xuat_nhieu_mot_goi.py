"""Pick several skills/workflows/agents, download ONE bundle, and import it back intact.

    python tests/run.py xuat_nhieu_mot_goi     (offline)

The ask: the Skills/Workflows pages had no "select all" and no "download selected", so
sharing 10 skills meant clicking Export 10 times and getting 10 zip files. Now you tick cards
(or Select all) and get a SINGLE naota-bundle that imports in one go.

What must stay pinned: manifest v1 keeps its shape (primary + items), so a multi-pick bundle
still opens in older Naota builds. `items` was always a list, so the importer needs nothing new.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


import share_bundle  # noqa: E402


def brain_dirs(root):
    """The three capability folders of a brain rooted at `root`, as keyword arguments."""
    root = Path(root)
    return {
        'agents_dir': root / 'agents',
        'workflows_dir': root / 'workflows',
        'skills_root': root / 'skills',
    }


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def seed_brain(root):
    """Two workflows, each using its own agent, each agent using its own skill; plus one stray skill."""
    dirs = brain_dirs(root)
    for folder in dirs.values():
        folder.mkdir(parents=True, exist_ok=True)
    for n in (1, 2):
        write(
            dirs['skills_root'] / f'skill-{n}' / 'SKILL.md',
            f'---\nname: Skill {n}\n---\nthân {n}\n',
        )
        write(
            dirs['agents_dir'] / f'agent-{n}.md',
            f'---\nname: Agent {n}\nrole: vai {n}\nskills:\n  - skill-{n}\n---\n',
        )
        write(
            dirs['workflows_dir'] / f'wf-{n}.md',
            f'---\nname: Wf {n}\nsteps:\n  - agent: agent-{n}\n    task: lam viec\n---\n',
        )
    write(dirs['skills_root'] / 'skill-le' / 'SKILL.md', '---\nname: Skill lẻ\n---\n')
    return dirs


EXPECTED_MEMBERS = (
    'workflows/wf-1.md',
    'workflows/wf-2.md',
    'agents/agent-1.md',
    'agents/agent-2.md',
    'skills/skill-1/SKILL.md',
    'skills/skill-2/SKILL.md',
)

with tempfile.TemporaryDirectory() as source_root:
    source_dirs = seed_brain(source_root)

    # ---- 1. A single slug (the old path) behaves exactly as before ----
    single_data, single_name = share_bundle.build_bundle('workflow', 'wf-1', **source_dirs)
    check(
        'single slug: still exports as before',
        bool(single_data) and single_name.endswith('.naota.zip'),
    )
    zipfile.ZipFile(io.BytesIO(single_data))  # must still be a readable zip
    check(
        'single slug: the file is named after the capability (unchanged)',
        single_name == 'Wf-1.naota.zip',
    )

    # ---- 2. Several slugs -> ONE bundle with every dependency ----
    bundle_data, bundle_name = share_bundle.build_bundle(
        'workflow', ['wf-1', 'wf-2'], **source_dirs
    )
    check('CANARY: picking 2 workflows yields ONE bundle', bool(bundle_data))
    bundle = zipfile.ZipFile(io.BytesIO(bundle_data))
    members = set(bundle.namelist())
    for member in EXPECTED_MEMBERS:
        check(f'bundle holds {member}', member in members)
    check('the stray skill is NOT swept in', 'skills/skill-le/SKILL.md' not in members)
    check('the file name states the count', bundle_name == 'naota-workflow-x2.naota.zip')

    manifest = json.loads(bundle.read('naota-bundle.json'))
    check(
        'manifest keeps the v1 shape (primary + items), so older Naota can import it',
        manifest.get('version') == 1
        and isinstance(manifest.get('primary'), dict)
        and isinstance(manifest.get('items'), list),
    )
    check('items has all 6 entries (2 wf + 2 agent + 2 skill)', len(manifest['items']) == 6)

    # A bogus slug in the list does not sink the whole bundle; it is skipped like before.
    partial_data, _ = share_bundle.build_bundle('workflow', ['wf-1', 'khong-co'], **source_dirs)
    check('an unknown slug is skipped and the bundle still comes out', bool(partial_data))

    # ---- 3. Round trip: import into an EMPTY brain and get the full set back ----
    with tempfile.TemporaryDirectory() as target_root:
        target = brain_dirs(target_root)
        outcome = share_bundle.import_bundle(bundle_data, bundle_name, **target)
        check('CANARY: re-import reports no errors', not outcome.get('errors'))

        def all_files(*paths):
            return all(p.is_file() for p in paths)

        check(
            'both workflows are back',
            all_files(target['workflows_dir'] / 'wf-1.md', target['workflows_dir'] / 'wf-2.md'),
        )
        check(
            'both agents are back',
            all_files(target['agents_dir'] / 'agent-1.md', target['agents_dir'] / 'agent-2.md'),
        )
        check(
            'both skills are back',
            all_files(
                target['skills_root'] / 'skill-1' / 'SKILL.md',
                target['skills_root'] / 'skill-2' / 'SKILL.md',
            ),
        )

# ---- 4. Endpoint and UI wiring ----
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    '/export takes a comma-separated slug list (multi-pick)',
    'str(slug or "").split(",")' in main_source,
)
check('/export caps how many it accepts', '1 <= len(slugs) <= 200' in main_source)

studio_js = (ROOT / 'dashboard' / 'studio.js').read_text(encoding='utf-8')
check(
    'the UI has Select all + Download selected, shared by all 3 pages',
    'function togglePickAll(kind' in studio_js and 'function downloadPicked(kind)' in studio_js,
)
for css_class, page in (('wf-sel', 'workflow'), ('sk2-sel', 'skill'), ('ag-sel', 'agent')):
    check(
        f'the {page} page has a tick box per card ({css_class})',
        f'class="{css_class}"' in studio_js,
    )
check(
    'system skills cannot be picked (not exportable, every brain already has them)',
    'skills.filter((skill) => !skill.system)' in studio_js,
)

if failures:
    print(f'\nFAIL {len(failures)} muc: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_xuat_nhieu_mot_goi: tat ca pass')
