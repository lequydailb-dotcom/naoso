"""Frontmatter delimiters are lines of their own, not any "---" in the text.

    python tests/run.py frontmatter_delimiter      (no network)

A workflow (chien-dich-tong-luc) had 16 steps but the server read 14. Its
`task:` said "phần đầu giữa hai dòng --- gồm", and every frontmatter reader
cut the YAML with
`text.split("---", 2)`, so the header ended mid-sentence, YAML failed or truncated, and the
later steps vanished without an error. This test pins:

1. A "---" inside a sentence of the frontmatter keeps every step (all
   readers).
2. For valid files the new splitter is byte-identical to the old split,
   checked on the real corpus of the repo, so nothing that worked changes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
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

_failures = []


def expect(name, cond, extra=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{extra}]' if extra and not cond else ''))
    if not cond:
        _failures.append(name)


def prior_split(text):
    """The behaviour before the change (`text.split("---", 2)`), kept here as
    the reference for valid files."""
    if not text.startswith('---'):
        return None
    parts = text.split('---', 2)
    return (parts[1], parts[2]) if len(parts) >= 3 else None


# == 1. The incident: "---" mid-sentence inside the frontmatter ==
STAGES = 16
stages_yaml = ''.join(
    f'  - agent: a{index}\n    task: buoc {index}\n' for index in range(1, STAGES + 1)
)
WORKFLOW = (
    '---\n'
    'name: Chiến dịch tổng lực\n'
    'task: Viết file theo mẫu, phần đầu giữa hai dòng --- gồm name, steps; xong thì báo.\n'
    'group: Marketing\n'
    'steps:\n' + stages_yaml + '---\n\nThân workflow.\n'
)

with tempfile.TemporaryDirectory() as d:
    p = Path(d) / 'wf.md'
    p.write_bytes(WORKFLOW.encode('utf-8'))
    meta, body = main._read_md(p)
    expect(
        f'main._read_md keeps all {STAGES} steps',
        len(meta.get('steps') or []) == STAGES,
        len(meta.get('steps') or []),
    )
    expect(
        'main._read_md keeps the sentence with --- intact',
        'giữa hai dòng --- gồm' in str(meta.get('task')),
        meta.get('task'),
    )
    expect('main._read_md body is the real body', body == 'Thân workflow.', repr(body))

    # Same file through _sua_meta_file: must not be flagged unreadable, must
    # keep all steps.
    output = main._sua_meta_file(p, lambda m: m.__setitem__('group', 'Sales'))
    meta2, _ = main._read_md(p)
    expect(
        '_sua_meta_file rewrites without losing steps',
        len(meta2.get('steps') or []) == STAGES and meta2.get('group') == 'Sales',
    )

for mod_name, func in (
    ('share_bundle._parse', share_bundle._parse),
    ('skill_router.split_frontmatter', skill_router.split_frontmatter),
    ('system_sync._split_frontmatter', system_sync._split_frontmatter),
):
    meta, body = func(WORKFLOW)
    expect(
        f'{mod_name} keeps all {STAGES} steps',
        len(meta.get('steps') or []) == STAGES,
        len(meta.get('steps') or []),
    )
    expect(
        f'{mod_name} body starts after the closing line',
        body.strip() == 'Thân workflow.',
        repr(body),
    )

fm, tags, tasks = main._scan_note_md(WORKFLOW)
expect('_scan_note_md reads the full frontmatter', len(fm.get('steps') or []) == STAGES)

# == 2. Edge cases of the delimiter itself ==
expect('no frontmatter -> None', fastyaml.split_frontmatter('hello\n---\nx\n') is None)
expect('unclosed frontmatter -> None', fastyaml.split_frontmatter('---\na: 1\n') is None)
expect('empty string -> None', fastyaml.split_frontmatter('') is None)
expect(
    "'---title' on line one is not a delimiter",
    fastyaml.split_frontmatter('---title\na: 1\n---\n') is None,
)
expect(
    'CRLF file splits',
    fastyaml.split_frontmatter('---\r\na: 1\r\n---\r\nbody') == ('\r\na: 1\r\n', '\r\nbody'),
)
expect(
    'trailing spaces on the delimiter lines are fine',
    fastyaml.split_frontmatter('---  \na: 1\n--- \nbody') == ('  \na: 1\n', ' \nbody'),
)
expect('empty frontmatter', fastyaml.split_frontmatter('---\n---\nbody') == ('\n', '\nbody'))
expect(
    'closing line at end of file', fastyaml.split_frontmatter('---\na: 1\n---') == ('\na: 1\n', '')
)
expect(
    "'----' line is not a closing delimiter",
    fastyaml.split_frontmatter('---\na: |\n  x\n----\nb: 2\n---\nbody')[0].endswith('b: 2\n'),
)
expect(
    "a '---' line inside the BODY stays in the body",
    fastyaml.split_frontmatter('---\na: 1\n---\nx\n---\ny') == ('\na: 1\n', '\nx\n---\ny'),
)

# == 3. Valid files: byte-identical to the old split on the real repo corpus ==
_SKIP = {'.git', '.venv', 'node_modules', '__pycache__'}
corpus = sorted(f for f in ROOT.rglob('*.md') if not _SKIP & set(f.relative_to(ROOT).parts))[:3000]
strings = []
for f in corpus:
    try:
        strings.append(
            (f.relative_to(ROOT).as_posix(), f.read_text(encoding='utf-8', errors='replace'))
        )
    except OSError:
        pass
# The repo ships few frontmatter files, so add the shapes Naota itself
# writes (_write_md).
for index, (meta, body) in enumerate(
    (
        ({'name': 'a', 'steps': [{'agent': 'x', 'task': 'y'}]}, 'Body\n\n---\n\nAfter a rule.'),
        ({'description': 'dài: có dấu hai chấm', 'tags': ['Sales', 'AI']}, ''),
        ({'name': 'Viết email'}, '# Tiêu đề\n- [ ] việc\n'),
    )
):
    p = Path(tempfile.mkdtemp(prefix='naota-fm-')) / f's{index}.md'
    main._write_md(p, meta, body)
    strings.append((f'synthetic-{index}', p.read_text(encoding='utf-8')))
n_same, differ = 0, []
for name, text in strings:
    new, prior = fastyaml.split_frontmatter(text), prior_split(text)
    if new is None and prior is None:
        continue
    if new == prior:
        n_same += 1
        continue
    # Allowed difference only when the old header was cut by a "---" that is
    # NOT a line of its own.
    if prior is not None and new is not None and len(new[0]) > len(prior[0]):
        continue
    differ.append(name)
expect(f'{n_same} frontmatter files split exactly as before', not differ, differ[:5])
expect('corpus is not empty (the comparison above actually ran)', n_same >= 10, n_same)

print()
if _failures:
    print(f'FAIL {len(_failures)} check(s)')
    sys.exit(1)
print('ALL OK')
