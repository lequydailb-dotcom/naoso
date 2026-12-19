"""A memory's frontmatter must stay readable after its source is stamped or the owner edits it.

    python tests/run.py memory_frontmatter_quotes

What went wrong before: `memory_control._join` emitted `key: value` lines with no quoting at
all. When `stamp_new_facts` rebuilt the frontmatter of a memory whose `description` contained a
colon, the YAML stopped parsing. The next stamp, or the next owner edit, then read the header as
an empty mapping and wrote back only its own keys, so `type`, `description`, `tags` and
`created` disappeared without any error.

Scenarios, in the order they run (they share one memory folder):
  1. stamping a valid memory adds `source`, leaves every other line alone, and still parses
  2. a second stamp is a no-op because the source is already there
  3. a memory the old writer already broke is skipped by stamp, never rewritten as empty
  4. editing that broken memory repairs it, reading back every key and quoting it correctly
  5. editing a header that cannot be parsed at all is refused and leaves the file untouched
  6. editing a valid memory keeps a colon in the description and the tags as a list
  7. a memory without a header gets a new one carrying the source
  8. a CRLF file still parses after the stamp and gains its source
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import datetime
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-mem-fm-'))

import fastyaml  # noqa: E402
import memory_control as mc  # noqa: E402

failed_checks = []

COLON_DESCRIPTION = 'Ghi chú: ví dụ có dấu hai chấm'
CREATED_DAY = datetime.date(2026, 11, 8)


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  {str(detail)[:400]}'
    print(line)
    if not passed:
        failed_checks.append(label)


def read_header(path):
    """Parsed frontmatter, None when there is none, or a short error string when it is broken."""
    parts = fastyaml.split_frontmatter(path.read_text(encoding='utf-8'))
    if not parts:
        return None
    try:
        return fastyaml.safe_load(parts[0])
    except Exception as exc:  # noqa: BLE001
        return f'YAML error: {type(exc).__name__}'


def as_mapping(header):
    return header if isinstance(header, dict) else {}


def keeps_type_and_created(header):
    return header.get('type') == 'preference' and header.get('created') == CREATED_DAY


def stamp(source):
    return mc.stamp_new_facts(memory_dir, source=source, since=0)


memory_dir = Path(tempfile.mkdtemp(prefix='naota-mem-fm-dir-')) / 'memory'
facts_dir = memory_dir / 'facts'
facts_dir.mkdir(parents=True)

GOOD_MEMORY = (
    '---\n'
    'type: preference\n'
    'description: "Ghi chú: ví dụ có dấu hai chấm"\n'
    'tags: [vi-du]\n'
    'created: 2026-11-08\n'
    '---\n'
    'Nội dung ký ức.\n'
)
# What the old unquoted writer produced from GOOD_MEMORY: the colon makes it invalid YAML.
OLD_WRITER_OUTPUT = (
    '---\n'
    'type: preference\n'
    'description: Ghi chú: ví dụ có dấu hai chấm\n'
    "tags: ['vi-du']\n"
    'created: 2026-11-08\n'
    '---\n'
    'Ký ức bị hỏng.\n'
)
UNPARSEABLE_MEMORY = '---\ntype: preference\n  description: [unclosed\n---\nKhông đọc được.\n'

# 1. Stamping keeps every other line exactly as it was.
good_file = facts_dir / 'vi-du.md'
good_file.write_text(GOOD_MEMORY, encoding='utf-8')
stamped_slugs = stamp('chat 2026-11-08 (abc12345)')
good_text = good_file.read_text(encoding='utf-8')
good_header = read_header(good_file)
check('1. stamp picked up the memory', 'vi-du' in stamped_slugs, stamped_slugs)
check('1. header still parses', isinstance(good_header, dict), good_header)
good_header = as_mapping(good_header)
check(
    '1. colon in the description survives',
    good_header.get('description') == COLON_DESCRIPTION,
    good_header,
)
check('1. tags are still a list', good_header.get('tags') == ['vi-du'], good_header)
check('1. type and created are still there', keeps_type_and_created(good_header), good_header)
check(
    '1. source was added',
    good_header.get('source') == 'chat 2026-11-08 (abc12345)',
    good_header,
)
check(
    '1. every original line is still present',
    all(line in good_text for line in GOOD_MEMORY.splitlines()),
    good_text,
)
check('1. body untouched', good_text.endswith('---\nNội dung ký ức.\n'), good_text)

# 2. Stamping again must not touch a memory that already has a source.
text_before_restamp = good_file.read_text(encoding='utf-8')
restamped_slugs = stamp('chat 2026-11-09 (def67890)')
check(
    '2. an already stamped memory is skipped',
    'vi-du' not in restamped_slugs and good_file.read_text(encoding='utf-8') == text_before_restamp,
)

# 3. Stamp must leave a header broken by the old writer exactly as it found it.
broken_file = facts_dir / 'hong.md'
broken_file.write_text(OLD_WRITER_OUTPUT, encoding='utf-8')
check(
    '3. old writer output really is invalid YAML',
    isinstance(read_header(broken_file), str),
    read_header(broken_file),
)
stamp('chat 2026-11-09 (def67890)')
check(
    '3. stamp does not rewrite the broken header',
    broken_file.read_text(encoding='utf-8') == OLD_WRITER_OUTPUT,
    broken_file.read_text(encoding='utf-8'),
)

# 4. An owner edit is what repairs it.
mc.edit_memory(memory_dir, 'hong', 'Ký ức đã sửa.')
repaired_header = read_header(broken_file)
check('4. header parses after the edit', isinstance(repaired_header, dict), repaired_header)
repaired_header = as_mapping(repaired_header)
check(
    '4. full description recovered',
    repaired_header.get('description') == COLON_DESCRIPTION,
    repaired_header,
)
check('4. tags recovered as a list', repaired_header.get('tags') == ['vi-du'], repaired_header)
check('4. type and created kept', keeps_type_and_created(repaired_header), repaired_header)
check(
    '4. flagged as owner edited and confirmed',
    repaired_header.get('origin') == 'owner-edited'
    and repaired_header.get('status') == 'confirmed',
    repaired_header,
)
check(
    '4. new body written',
    broken_file.read_text(encoding='utf-8').endswith('---\nKý ức đã sửa.\n'),
)
listing_by_slug = {item['slug']: item for item in mc.list_memories(memory_dir)}
check(
    '4. the memory list shows its type',
    listing_by_slug.get('hong', {}).get('type') == 'preference',
    listing_by_slug.get('hong'),
)

# 5. A header nobody can parse: the edit is refused and nothing is written.
unparseable_file = facts_dir / 'khong-doc-duoc.md'
unparseable_file.write_text(UNPARSEABLE_MEMORY, encoding='utf-8')
edit_refused = False
try:
    mc.edit_memory(memory_dir, 'khong-doc-duoc', 'Ghi đè?')
except ValueError:
    edit_refused = True
check('5. edit of an unparseable header is refused', edit_refused)
check('5. file left as it was', unparseable_file.read_text(encoding='utf-8') == UNPARSEABLE_MEMORY)
stamp('chat x')
check(
    '5. stamp leaves it alone as well',
    unparseable_file.read_text(encoding='utf-8') == UNPARSEABLE_MEMORY,
)

# 6. Editing a valid memory carries its values through.
valid_edit_file = facts_dir / 'hop-le.md'
valid_edit_file.write_text(GOOD_MEMORY.replace('Nội dung ký ức.', 'Cũ.'), encoding='utf-8')
mc.edit_memory(memory_dir, 'hop-le', 'Mới.', type_='business')
edited_header = read_header(valid_edit_file)
check('6. header parses after the edit', isinstance(edited_header, dict), edited_header)
edited_header = as_mapping(edited_header)
check(
    '6. colon in the description kept',
    edited_header.get('description') == COLON_DESCRIPTION,
    edited_header,
)
check('6. tags kept as a list', edited_header.get('tags') == ['vi-du'], edited_header)
check('6. the new type was written', edited_header.get('type') == 'business', edited_header)

# 7. A bare memory with no header gets one.
bare_file = facts_dir / 'tran.md'
bare_file.write_text('Chỉ có nội dung.\n', encoding='utf-8')
stamp('chat: có dấu hai chấm')
bare_header = read_header(bare_file)
check(
    '7. a header was created with the source',
    isinstance(bare_header, dict) and bare_header.get('source') == 'chat: có dấu hai chấm',
    bare_header,
)
check(
    '7. body kept',
    bare_file.read_text(encoding='utf-8').endswith('---\nChỉ có nội dung.\n'),
)

# 8. Windows line endings.
crlf_file = facts_dir / 'crlf.md'
crlf_file.write_bytes(GOOD_MEMORY.replace('\n', '\r\n').encode('utf-8'))
stamp('chat crlf')
crlf_header = read_header(crlf_file)
check(
    '8. CRLF memory parses and carries the source',
    isinstance(crlf_header, dict)
    and crlf_header.get('source') == 'chat crlf'
    and crlf_header.get('description') == COLON_DESCRIPTION,
    crlf_header,
)

if failed_checks:
    raise SystemExit(f'{len(failed_checks)} check(s) failed: {failed_checks}')
print('all ok')
