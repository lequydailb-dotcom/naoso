"""Recall reports a memory conflict only for two records that disagree on one specific subject.

Run with `python tests/run.py memory_conflict_labels`. No model, no network.

The bug: retrieve() paired any two recalled records from different files whose `subject`
matched, and the subject was simply the text before a paragraph's first ":" (or else its
heading). A report had added generic labels such as "Vì sao:", yet every other shared label
still collided. One brain starts its memories with a brand tag ("GROUP: ...", "SOHO: ..."), so
57 files had subject `group` and chat showed a bogus conflict on nearly every turn (1844 file
pairs). Shared headings did the same: "## Bài học (tự học)", which the core writes into every
memory/agents/<slug>/MEMORY.md, plus "Liên quan", "Luật chủ đạo" and "Quyết định đã chốt".

The current rule (`_label_subject` in server/memory_index.py): only a leading label of at least
two words that is not generic yields a subject. A one-word label is a tag; a real label right
after it still counts, prefixed by the tag. Headings never yield a subject. A real index on a
temporary brain is used to check that:
- the false positives from the report produce no conflict, including at the report's scale;
- "Giá gói Pro: 500k" in one file and "Giá gói Pro: 700k" in another is still a conflict,
  with or without a tag in front.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-conflict-labels-'))
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import memory_index  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:400] + ']'
    print(line)
    if not passed:
        failures.append(label)


def recall(files, query, limit=12):
    """Lay `files` out in a new brain and run `query` against a new index over it."""
    workdir = Path(tempfile.mkdtemp(prefix='naota-conflict-labels-'))
    brain = workdir / 'b'
    for rel_path, body in files.items():
        target = brain / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding='utf-8')
    return memory_index.MemoryIndex(workdir / 'state').retrieve(brain, query, limit=limit)


def recalled_files(result):
    return {record['content_ref'] for record in result.records}


def conflicting_pairs(result):
    file_of = {record['record_id']: record['content_ref'] for record in result.records}
    return [
        tuple(sorted((file_of.get(left), file_of.get(right)))) for left, right in result.conflicts
    ]


def expect_no_conflict(label, result):
    check(label, not result.conflicts, conflicting_pairs(result))


FRONT = '---\ntype: business\n---\n'

# Part 1: the subject rule by itself.
SUBJECT_CASES = [
    ('a specific label is the subject', '- Giá gói Pro: 500k một tháng.', 'gia goi pro'),
    ('a one-word tag is not a subject', 'GROUP: khách sỉ được giảm 10 phần trăm.', ''),
    ('a bold one-word tag is not a subject', '**SOHO:** giao hàng trong ngày.', ''),
    (
        'a real label behind a tag counts, scoped by the tag',
        'GROUP: Giá gói Pro: 500k.',
        'group gia goi pro',
    ),
    ('a generic label behind a tag is still nothing', 'GROUP: Lưu ý: gọi trước khi giao.', ''),
    ('two tags in a row are nothing (one level only)', 'GROUP: SOHO: giá 500k.', ''),
    ('a generic label is not a subject', '**Vì sao:** chủ dặn.', ''),
    (
        'a section name written as a label is not a subject',
        '**Quyết định đã chốt:** dùng giao hàng nhanh.',
        '',
    ),
    ('no label, no subject', 'Khách sỉ được giảm 10 phần trăm.', ''),
]
for label, paragraph, subject in SUBJECT_CASES:
    found = memory_index._label_subject(paragraph)
    check(label, found == subject, found)

# Part 2: the false positives listed in the report.
result = recall(
    {
        'memory/facts/group-si.md': FRONT
        + 'GROUP: khách sỉ mua trên 10 hộp được giảm 10 phần trăm.\n',
        'memory/facts/group-giao.md': FRONT
        + 'GROUP: giao hàng nội thành trong ngày, ngoại thành hai ngày.\n',
    },
    'GROUP khách sỉ giảm giá và giao hàng',
)
check('brand tag: both facts are recalled', len(result.records) == 2, recalled_files(result))
expect_no_conflict('brand tag: two unrelated GROUP facts are no conflict', result)
check(
    'brand tag: no context item names a conflict',
    not any(item.conflicts_with for item in result.context_items()),
)

many_group_files = {
    f'memory/facts/group-{n}.md': FRONT
    + f'**GROUP:** chương trình khuyến mãi số {n} cho khách sỉ, áp dụng tới cuối tháng.\n'
    for n in range(12)
}
result = recall(many_group_files, 'GROUP chương trình khuyến mãi khách sỉ')
check(
    'brand tag at scale: many GROUP files recalled',
    len(result.records) >= 6,
    len(result.records),
)
expect_no_conflict('brand tag at scale: no conflict', result)

AGENT_MEMORY = '# {name}\n\nViết ngắn gọn.\n\n## Bài học (tự học)\n- {lesson}\n'
agent_lessons = {
    'sales': ('Sales', 'Báo giá luôn kèm phí ship cho khách.'),
    'writer': ('Writer', 'Bài Facebook giữ dưới 150 chữ cho khách.'),
    'support': ('Support', 'Trả lời khách trong 5 phút đầu.'),
}
agent_files = {
    f'memory/agents/{slug}/MEMORY.md': AGENT_MEMORY.format(name=name, lesson=lesson)
    for slug, (name, lesson) in agent_lessons.items()
}
result = recall(agent_files, 'bài học tự học cho khách')
check(
    'core lessons heading: all three agent memories recalled',
    set(agent_files) <= recalled_files(result),
    recalled_files(result),
)
expect_no_conflict(
    "core lessons heading: '## Bài học (tự học)' in several agents is no conflict", result
)

SECTIONED = (
    FRONT
    + '# {title}\n\n{body}\n\n## Liên quan\n- {link}\n\n## Luật chủ đạo\n{rule}\n\n'
    + '## Quyết định đã chốt\n{decision}\n'
)
result = recall(
    {
        'memory/facts/hop-qua.md': SECTIONED.format(
            title='Hộp quà Tết',
            body='Hộp quà Tết giá 120 nghìn.',
            link='[[Tết]] và [[Hộp quà]]',
            rule='Luôn gói giấy đỏ cho hộp quà.',
            decision='Chốt nhập 500 hộp quà trước rằm tháng chạp.',
        ),
        'memory/facts/giao-hang.md': SECTIONED.format(
            title='Giao hàng',
            body='Giao nội thành 20 nghìn.',
            link='[[Ship]] và [[Grab]]',
            rule='Luôn gọi khách trước khi giao.',
            decision='Chốt dùng Grab cho đơn gấp.',
        ),
    },
    'liên quan luật chủ đạo quyết định đã chốt hộp quà giao hàng',
)
check(
    'shared headings: both files recalled',
    recalled_files(result) == {'memory/facts/hop-qua.md', 'memory/facts/giao-hang.md'},
    recalled_files(result),
)
expect_no_conflict(
    "shared headings: 'Liên quan', 'Luật chủ đạo', 'Quyết định đã chốt' are no conflict", result
)

result = recall(
    {
        'memory/facts/chot-a.md': FRONT
        + '**Quyết định đã chốt:** dùng Grab cho mọi đơn gấp trong nội thành.\n',
        'memory/facts/chot-b.md': FRONT
        + '**Quyết định đã chốt:** nhập thêm 500 hộp quà trước Tết.\n',
    },
    'quyết định đã chốt grab hộp quà',
)
check('section name as a label: both recalled', len(result.records) == 2, recalled_files(result))
expect_no_conflict('section name as a label: no conflict', result)

# Part 3: a real disagreement is still reported.
PRO_A, PRO_B = 'memory/facts/gia-pro-a.md', 'memory/facts/gia-pro-b.md'
result = recall(
    {
        PRO_A: FRONT + '- Giá gói Pro: 500k một tháng.\n',
        PRO_B: FRONT + '- Giá gói Pro: 700k một tháng.\n',
    },
    'giá gói pro bao nhiêu',
)
check(
    'CANARY: the same specific subject with two values in two files is a conflict',
    conflicting_pairs(result) == [(PRO_A, PRO_B)],
    conflicting_pairs(result),
)
partners = {item.id: item.conflicts_with for item in result.context_items()}
check(
    'CANARY: each side of the conflict names the other',
    len(partners) == 2
    and all(len(others) == 1 and others[0] in partners for others in partners.values()),
    partners,
)

result = recall(
    {
        PRO_A: FRONT + 'GROUP: Giá gói Pro: 500k một tháng.\n',
        PRO_B: FRONT + 'GROUP: Giá gói Pro: 700k một tháng.\n',
        'memory/facts/soho-pro.md': FRONT + 'SOHO: Giá gói Pro: 900k một tháng.\n',
    },
    'giá gói pro bao nhiêu',
)
check(
    'CANARY: behind a brand tag the same subject is still a conflict',
    conflicting_pairs(result) == [(PRO_A, PRO_B)],
    conflicting_pairs(result),
)

check(
    'the schema version moved, so old indexes rebuild with the new subjects',
    memory_index.INDEX_SCHEMA_VERSION not in ('memory-index-v3', 'memory-index-v4'),
    memory_index.INDEX_SCHEMA_VERSION,
)

print()
if failures:
    print(f'FAIL - {len(failures)} check(s): ' + '; '.join(failures))
    raise SystemExit(1)
print('OK - test_memory_conflict_labels: all pass')
