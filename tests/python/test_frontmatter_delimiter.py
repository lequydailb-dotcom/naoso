"""A frontmatter delimiter is a line by itself, not any "---" that appears in the text.

Run with: python tests/run.py frontmatter_delimiter      (no network)

The workflow chien-dich-tong-luc had 16 steps, yet the server only saw 14. Its `task:` read
"phần đầu giữa hai dòng --- gồm", and every frontmatter reader cut the YAML with
`text.split("---", 2)`. The header therefore stopped halfway through that sentence, YAML either
failed or got truncated, and the last steps disappeared without any error. Pinned here:

1. A "---" inside a frontmatter sentence keeps every step, in every reader.
2. On valid files the new splitter returns exactly what the old split did, measured on the real
   corpus of this repo, so nothing that used to work changes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path)
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-fm-state-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import fastyaml  # noqa: E402
import share_bundle  # noqa: E402
import skill_router  # noqa: E402
import system_sync  # noqa: E402
import main  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


def legacy_split(text):
    """What the code did before (`text.split("---", 2)`), the yardstick for valid files."""
    if not text.startswith('---'):
        return None
    pieces = text.split('---', 2)
    if len(pieces) < 3:
        return None
    return pieces[1], pieces[2]


def step_count(meta):
    return len(meta.get('steps') or [])


split = fastyaml.split_frontmatter

# Part 1, the incident: "---" in the middle of a frontmatter sentence.
STEPS = 16
step_lines = [f'  - agent: a{n}\n    task: buoc {n}\n' for n in range(1, STEPS + 1)]
WORKFLOW = (
    '---\n'
    'name: Chiến dịch tổng lực\n'
    'task: Viết file theo mẫu, phần đầu giữa hai dòng --- gồm name, steps; xong thì báo.\n'
    'group: Marketing\n'
    'steps:\n' + ''.join(step_lines) + '---\n\nThân workflow.\n'
)

with tempfile.TemporaryDirectory() as folder:
    workflow_file = Path(folder) / 'wf.md'
    workflow_file.write_bytes(WORKFLOW.encode('utf-8'))
    meta, body = main._read_md(workflow_file)
    check(f'main._read_md keeps all {STEPS} steps', step_count(meta) == STEPS, step_count(meta))
    check(
        'main._read_md leaves the sentence containing --- whole',
        'giữa hai dòng --- gồm' in str(meta.get('task')),
        meta.get('task'),
    )
    check('main._read_md returns the actual body', body == 'Thân workflow.', repr(body))

    # Through _sua_meta_file the same file must not be marked unreadable and must keep its steps.
    main._sua_meta_file(workflow_file, lambda m: m.__setitem__('group', 'Sales'))
    rewritten, _ = main._read_md(workflow_file)
    check(
        '_sua_meta_file rewrites the file without dropping steps',
        step_count(rewritten) == STEPS and rewritten.get('group') == 'Sales',
    )

READERS = (
    ('share_bundle._parse', share_bundle._parse),
    ('skill_router.split_frontmatter', skill_router.split_frontmatter),
    ('system_sync._split_frontmatter', system_sync._split_frontmatter),
)
for reader_name, reader in READERS:
    meta, body = reader(WORKFLOW)
    check(f'{reader_name} keeps all {STEPS} steps', step_count(meta) == STEPS, step_count(meta))
    check(
        f'{reader_name}: the body begins after the closing line',
        body.strip() == 'Thân workflow.',
        repr(body),
    )

note_meta, _tags, _tasks = main._scan_note_md(WORKFLOW)
check('_scan_note_md reads the whole frontmatter', step_count(note_meta) == STEPS)

# Part 2: edge cases of the delimiter itself.
check('no frontmatter gives None', split('hello\n---\nx\n') is None)
check('a frontmatter that never closes gives None', split('---\na: 1\n') is None)
check('an empty string gives None', split('') is None)
check("'---title' on the first line is not a delimiter", split('---title\na: 1\n---\n') is None)
check('a CRLF file splits', split('---\r\na: 1\r\n---\r\nbody') == ('\r\na: 1\r\n', '\r\nbody'))
check(
    'trailing spaces on delimiter lines are accepted',
    split('---  \na: 1\n--- \nbody') == ('  \na: 1\n', ' \nbody'),
)
check('an empty frontmatter', split('---\n---\nbody') == ('\n', '\nbody'))
check('a closing line at the very end of the file', split('---\na: 1\n---') == ('\na: 1\n', ''))
check(
    "a '----' line does not close the frontmatter",
    split('---\na: |\n  x\n----\nb: 2\n---\nbody')[0].endswith('b: 2\n'),
)
check(
    "a '---' line in the BODY stays part of the body",
    split('---\na: 1\n---\nx\n---\ny') == ('\na: 1\n', '\nx\n---\ny'),
)

# Part 3: valid files split exactly as before, over the real repo corpus.
IGNORED_DIRS = {'.git', '.venv', 'node_modules', '__pycache__'}


def repo_markdown(limit=3000):
    found = (
        path for path in ROOT.rglob('*.md') if not IGNORED_DIRS & set(path.relative_to(ROOT).parts)
    )
    return sorted(found)[:limit]


samples = []
for path in repo_markdown():
    try:
        content = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        continue
    samples.append((path.relative_to(ROOT).as_posix(), content))

# Few frontmatter files ship in the repo, so add the shapes Naota itself writes (_write_md).
WRITTEN_SHAPES = (
    ({'name': 'a', 'steps': [{'agent': 'x', 'task': 'y'}]}, 'Body\n\n---\n\nAfter a rule.'),
    ({'description': 'dài: có dấu hai chấm', 'tags': ['Sales', 'AI']}, ''),
    ({'name': 'Viết email'}, '# Tiêu đề\n- [ ] việc\n'),
)
for index, (meta, body) in enumerate(WRITTEN_SHAPES):
    target = Path(tempfile.mkdtemp(prefix='naota-fm-')) / f's{index}.md'
    main._write_md(target, meta, body)
    samples.append((f'synthetic-{index}', target.read_text(encoding='utf-8')))

identical = 0
mismatches = []
for sample_name, content in samples:
    current, previous = split(content), legacy_split(content)
    if current is None and previous is None:
        continue
    if current == previous:
        identical += 1
        continue
    # The one accepted difference: the old header was cut short by a "---" that is not on its own line.
    if previous is not None and current is not None and len(current[0]) > len(previous[0]):
        continue
    mismatches.append(sample_name)
check(f'{identical} frontmatter files split exactly as before', not mismatches, mismatches[:5])
check('the corpus is not empty (the comparison really ran)', identical >= 10, identical)

print()
if failed_checks:
    print(f'FAIL {len(failed_checks)} check(s)')
    sys.exit(1)
print('ALL OK')
