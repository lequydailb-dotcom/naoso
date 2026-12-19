"""Checks for naota_wiki, the tool that searches a brain's wiki/ and sources/ folders.

    python tests/python/test_wiki_recall.py      (offline, no model engine)

Before this tool, a wiki question meant loading wiki/index.md (roughly 20,000 characters once a
brain holds 200 pages) and then whole pages on top. Now the tool keeps an index of both folders,
follows a [[link]] one hop, returns a single section of a page, draws a short map, and reports
what it dropped when a budget forced a cut.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-wiki-state-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-wiki-brains-')
os.environ.pop('NAOTA_WIKI_RECALL', None)

import wiki_recall as wr  # noqa: E402

failures = []


def expect(label, passed, detail=''):
    if passed:
        print('ok   ' + label)
        return
    print('FAIL ' + label + f'\n     {str(detail)[:400]}')
    failures.append(label)


def put_note(root: Path, relative: str, body: str):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding='utf-8')


def temp_dir(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix))


def first_passage(answer):
    return next((row for row in answer.splitlines() if row.startswith('[')), '')


BRAIN = temp_dir('naota-wiki-brain-')
DB_DIR = temp_dir('naota-wiki-db-')
WIKI = BRAIN / '07 - Wiki'
MARKER = 'nước mắm đặc biệt'

# The sample brain. The phrase in MARKER only lives in files the index must skip.
SAMPLE_NOTES = {
    '07 - Wiki/Pareto.md': (
        '---\ntype: wiki\n---\n# Pareto\n\nNguyên lý 80/20 trong bán hàng.\n\n## Áp dụng\n\n'
        '80% doanh thu đến từ 20% khách. Chăm kỹ nhóm khách này.\n\n## Giới hạn\n\n'
        'Không phải lúc nào cũng đúng tỉ lệ 80/20.\n'
    ),
    '07 - Wiki/marketing/Phễu 8+2.md': (
        '# Phễu 8+2\n\nPhễu gồm 8 bước nuôi dưỡng và 2 bước chốt đơn hàng. '
        'Liên quan [[Pareto]], [[07 - Wiki/marketing/Email nuôi dưỡng|chuỗi email]] '
        'và [[Trang chưa có]].\n'
    ),
    '07 - Wiki/marketing/Email nuôi dưỡng.md': (
        '# Email nuôi dưỡng\n\nMỗi email một ý, gửi cách nhau 2 ngày. '
        'Xem [[Phễu 8+2#Bước chốt]].\n'
    ),
    '07 - Wiki/Mồ côi.md': '# Mồ côi\n\nTrang này không link tới đâu về chủ đề quạt trần.\n',
    '07 - Wiki/index.md': f'# Index\n\n- [[Pareto]] {MARKER}\n',
    '07 - Wiki/log.md': f'## [2026-12-01] ingest | {MARKER}\n',
    '07 - Wiki/_open-questions.md': f'- {MARKER}?\n',
    '07 - Wiki/.hidden/Ẩn.md': f'# Ẩn\n\n{MARKER}\n',
    'sources/sach-80-20.md': (
        '---\ntype: source\n---\n# Sách 80/20\n\nTóm tắt sách về nguyên lý Pareto: '
        '80% kết quả từ 20% nguyên nhân. Ghi chú thêm [[Pareto]] và [[2026-12-01]].\n'
    ),
    '01 - Daily Log/2026-12-01.md': f'# Nhật ký\n\n{MARKER} trong nhật ký\n',
    '07 - Wiki/notes.txt': f'{MARKER}\n',
}
for relative, body in SAMPLE_NOTES.items():
    put_note(BRAIN, relative, body)


def tool(args, root=BRAIN, state=DB_DIR):
    return wr.run_tool(str(root), args, state)


def try_symlink(target, link):
    """Make a symlink; False where the OS refuses (Windows without the privilege)."""
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        return False
    return True


# ---- Part 1: which files the index takes ----
indexed, was_truncated = wr.scan(BRAIN)
kind_by_path = {item.rel: item.kind for item in indexed}
indexed_paths = set(kind_by_path)
expect(
    'pages in wiki/ and sources/ are indexed and tagged by kind',
    kind_by_path.get('07 - Wiki/Pareto.md') == 'wiki'
    and kind_by_path.get('sources/sach-80-20.md') == 'source',
    sorted(indexed_paths),
)
skipped_tails = ('index.md', 'log.md', '_open-questions.md', 'notes.txt')
expect(
    'index.md, log.md, files starting with _, hidden folders and non-.md files stay out',
    not any(path.endswith(skipped_tails) or '/.hidden/' in path for path in indexed_paths),
    sorted(indexed_paths),
)
expect(
    'notes in other folders of the brain stay out',
    not any(path.startswith('01 - Daily Log') for path in indexed_paths),
)
expect(
    'scanning a brain without wiki/ or sources/ does not invent those folders',
    not wr.layer_dirs(temp_dir('naota-wiki-bare-')) and not was_truncated,
)

answer = tool({'op': 'search', 'query': MARKER})
expect(
    'text found only in skipped files never shows up',
    'Nothing in wiki/ or sources/' in answer,
    answer,
)

secret = temp_dir('naota-wiki-outside-') / 'secret.md'
secret.write_text('# Secret\n\nmật khẩu ngân hàng 123456\n', encoding='utf-8')
escape_link = WIKI / 'Liên kết.md'
if try_symlink(secret, escape_link):
    expect(
        'a symlink pointing outside the brain is left out of the index',
        '07 - Wiki/Liên kết.md' not in {item.rel for item in wr.scan(BRAIN)[0]},
    )
    expect(
        'its text cannot be found by searching',
        '123456' not in tool({'op': 'search', 'query': 'mật khẩu ngân hàng'}),
    )
    expect(
        'and it cannot be read by name',
        tool({'op': 'read', 'page': 'Liên kết'}).startswith('ERROR'),
    )
    escape_link.unlink()

# A broken file should only cost that one file; the rest of the brain still answers.
troublemakers = []
loop_a, loop_b = WIKI / 'Vòng A.md', WIKI / 'Vòng B.md'
if try_symlink(loop_b, loop_a) and try_symlink(loop_a, loop_b):
    troublemakers += [loop_a, loop_b]
if os.name != 'nt':  # Linux keeps raw bytes in names, e.g. after unzipping a legacy archive
    bad_name = os.path.join(os.fsencode(WIKI), b'cu\xe1 ma\xff.md')
    with open(bad_name, 'wb') as handle:
        handle.write('# Cũ\n\nghi chú tên lạ\n'.encode('utf-8'))
    troublemakers.append(bad_name)
if troublemakers:
    expect(
        'symlink loops and names that are not UTF-8 do not stop the tool',
        tool({'op': 'map'}).startswith('Knowledge map:')
        and 'passages' in tool({'op': 'search', 'query': 'Pareto'}),
    )
    for path in troublemakers:
        os.unlink(path)

# ---- Part 2: searching ----
answer = tool({'op': 'search', 'query': 'Pareto 80/20'})
top = first_passage(answer)
expect(
    'results are passages, best match first',
    'passages from wiki/ and sources/' in answer.splitlines()[0],
    answer[:300],
)
expect(
    'a wiki page outranks a source that says the same',
    'Pareto' in top and 'Sách' not in top,
    top,
)
expect(
    'every passage shows its id and which lines it covers',
    top.split(']')[0][1:].isdigit() and '(lines ' in top,
)
expect(
    'pages one [[link]] away are suggested too',
    'Linked to these notes' in answer and 'Phễu 8+2' in answer,
    answer[-300:],
)

answer = tool({'op': 'search', 'query': 'don hang chot'})
expect(
    'a query without Vietnamese accents (đ too) still matches', 'Phễu 8+2' in answer, answer[:200]
)

answer = tool({'op': 'search', 'query': 'zzqx khôngcó'})
expect('no match is reported as the wiki not covering it', 'does not cover it' in answer, answer)
expect('a blank query is refused', tool({'op': 'search', 'query': ' '}).startswith('ERROR'))
expect('an op the tool does not know is refused', tool({'op': 'delete'}).startswith('ERROR'))
expect(
    'a missing brain path is refused', wr.run_tool('', {'op': 'map'}, DB_DIR).startswith('ERROR')
)

# ---- Part 3: cutting to a budget, and saying so ----
blocks = [('first', 'A' * 900), ('second', 'B' * 900), ('third', 'C' * 900)]
trimmed = wr.render_budget('Head:', blocks, 1500)
expect(
    'the top block survives even when it alone passes the budget',
    'A' * 900 in trimmed and 'B' * 900 not in trimmed,
    trimmed[:200],
)
expect(
    'the cut lists the dropped blocks and the max_chars that would keep them',
    'second' in trimmed and 'third' in trimmed and 'max_chars=' in trimmed,
    trimmed[-300:],
)
roomy = wr.render_budget('Head:', blocks, 24000)
expect(
    'with room for everything nothing is dropped',
    all(letter * 900 in roomy for letter in 'ABC') and 'max_chars=' not in roomy,
)

crowded = temp_dir('naota-wiki-big-')
for number in range(40):
    filler = f'quạt trần tiết kiệm điện mẫu {number}. ' * 40
    put_note(crowded, f'wiki/Trang {number}.md', f'# Trang {number}\n\n' + filler + '\n')
answer = tool({'op': 'search', 'query': 'quạt trần tiết kiệm điện', 'limit': 20}, root=crowded)
expect('a busy search keeps to the default budget', len(answer) <= wr.SEARCH_MAX + 400, len(answer))
expect('and tells what was left out', 'max_chars=' in answer or 'narrow' in answer, answer[-300:])

# ---- Part 4: reading ----
answer = tool({'op': 'read', 'page': '[[Pareto#Áp dụng]]'})
expect(
    'a [[Page#Section]] link returns that section alone',
    '80% doanh thu' in answer and 'Không phải lúc nào' not in answer,
    answer,
)
expect(
    'a section reply names the file and the lines it came from',
    'lines ' in answer and '07 - Wiki/Pareto.md' in answer,
)
answer = tool({'op': 'read', 'page': 'Pareto', 'section': 'gioi han'})
expect(
    'section names match with accents left off',
    'Không phải lúc nào' in answer and '80% doanh thu' not in answer,
    answer,
)
answer = tool({'op': 'read', 'page': 'Pareto', 'section': 'Không có mục này'})
expect(
    'asking for a missing section lists the real headings',
    answer.startswith('ERROR') and 'Áp dụng' in answer,
    answer,
)
answer = tool({'op': 'read', 'page': 'Pareto'})
expect(
    'a short page comes back whole with incoming and outgoing links',
    'Nguyên lý 80/20' in answer and 'Linked from:' in answer,
    answer,
)
answer = tool({'op': 'read', 'page': '07 - Wiki/marketing/Phễu 8+2.md'})
expect(
    'a page can be named by its file path',
    '8 bước nuôi dưỡng' in answer and 'Links to:' in answer,
    answer,
)
answer = tool({'op': 'read', 'page': 'Không tồn tại'})
expect(
    'a page that does not exist is refused rather than guessed',
    answer.startswith('ERROR') and 'no note' in answer,
    answer,
)

chapters = ''.join(
    f'## Mục {n}\n\n' + f'Nội dung mục {n} rất dài. ' * 120 + '\n\n' for n in range(12)
)
put_note(BRAIN, '07 - Wiki/Dài.md', '# Dài\n\nMở đầu ngắn.\n\n' + chapters)
answer = tool({'op': 'read', 'page': 'Dài'})
expect(
    'a long page read without a section gives an outline, not the body',
    'outline' in answer and '## Mục 3' in answer and 'Nội dung mục 3' not in answer,
    answer[:400],
)
expect(
    'that outline still carries the intro under the title', 'Mở đầu ngắn.' in answer, answer[:400]
)
answer = tool({'op': 'read', 'page': 'Dài', 'section': 'Mục 3'})
expect(
    'a section of the long page can then be read by itself',
    'Nội dung mục 3' in answer and 'Nội dung mục 4' not in answer,
)

recording = BRAIN / 'sources/băng ghi âm.md'
recording.write_text('băng ghi âm cuộc họp ' * 5000, encoding='utf-8')  # 100,000 chars, one line
answer = tool({'op': 'read', 'page': 'băng ghi âm', 'max_chars': 1500})
expect(
    'a single line longer than the budget gets cut mid-line',
    len(answer) <= 1500 + 300 and 'Cut inside line 1' in answer,
    (len(answer), answer[-300:]),
)
recording.unlink()

passage_id = first_passage(tool({'op': 'search', 'query': 'chăm kỹ nhóm khách'})).split(']')[0][1:]
answer = tool({'op': 'read', 'id': passage_id})
expect(
    'reading by passage id returns it with its surroundings',
    f'Passage {passage_id}' in answer and 'Chăm kỹ' in answer,
    answer[:300],
)
expect(
    'an id that does not exist asks for a new search',
    'search again' in tool({'op': 'read', 'id': 999999}),
)

# ---- Part 5: the map ----
attachments = BRAIN / 'attachments'
attachments.mkdir()
(attachments / 'anh-1.jpg').write_bytes(b'\xff\xd8')
(attachments / 'bao-cao.pdf').write_bytes(b'%PDF')
put_note(
    BRAIN,
    'sources/ảnh chụp.md',
    '# Ảnh chụp\n\n![[anh-1.jpg]] và [[bao-cao.pdf]] và ![[khong-co.png]]\n',
)
knowledge_map = tool({'op': 'map'})
expect(
    'the map opens with counts of pages, sources and links',
    knowledge_map.startswith('Knowledge map:') and 'wiki pages' in knowledge_map,
    knowledge_map,
)
expect('the map is short', len(knowledge_map) <= wr.MAP_MAX, len(knowledge_map))
expect(
    'the most linked page leads, shown by its short name',
    'Most linked: Phễu 8+2 (3), Pareto (2)' in knowledge_map,
    knowledge_map,
)
expect(
    'wiki pages nobody links to are listed',
    'Orphans' in knowledge_map and 'Mồ côi' in knowledge_map,
    knowledge_map,
)
expect(
    'links to missing pages are listed',
    'Broken links' in knowledge_map and '[[trang chưa có]]' in knowledge_map,
    knowledge_map,
)
expect(
    'a link to a note in another folder is not counted broken',
    '2026-12-01' not in knowledge_map,
    knowledge_map,
)
expect(
    'embedded images and PDFs that exist are not counted broken',
    'anh-1.jpg' not in knowledge_map and 'bao-cao.pdf' not in knowledge_map,
    knowledge_map,
)
expect(
    'an embed of a missing file is counted broken',
    '[[khong-co.png]]' in knowledge_map,
    knowledge_map,
)
expect(
    'folders are summed up to two levels deep',
    '07 - Wiki/marketing 2' in knowledge_map,
    knowledge_map,
)

expect(
    'an empty brain says it has no notes',
    tool({'op': 'map'}, root=temp_dir('naota-wiki-empty-')) == wr.NO_NOTES,
)

# ---- Part 6: keeping the index up to date ----
index_engine = wr.engine(DB_DIR)
started = time.time()
index_engine.sync(BRAIN)
expect('syncing a brain with no changes is quick', time.time() - started < 1.0)
put_note(
    BRAIN, '07 - Wiki/Mồ côi.md', '# Mồ côi\n\nGiờ có nhắc [[Pareto]] và chuyện máy lọc nước.\n'
)
answer = tool({'op': 'search', 'query': 'máy lọc nước'})
expect('a page edited after indexing is searched by its new text', 'Mồ côi' in answer, answer[:200])
knowledge_map = tool({'op': 'map'})
expect('the edit updates the link counts', 'Pareto (3)' in knowledge_map, knowledge_map)
orphan_row = knowledge_map.split('Orphans', 1)[-1].split('\n', 1)[0]
expect('linking out does not stop a page being an orphan', 'Mồ côi' in orphan_row, knowledge_map)
(WIKI / 'Mồ côi.md').unlink()
expect(
    'a page removed from disk drops out of search',
    'Nothing' in tool({'op': 'search', 'query': 'máy lọc nước'}),
)

# ---- Part 7: how the tool is plugged in ----
os.environ['NAOTA_WIKI_RECALL'] = '0'
expect('setting NAOTA_WIKI_RECALL=0 switches the tool off', not wr.tool_available())
os.environ.pop('NAOTA_WIKI_RECALL', None)
expect('without the variable the tool is on', wr.tool_available())

spec, route_entry = wr.build(str(BRAIN), DB_DIR)
expect(
    'the tool only reads',
    route_entry['effect'] == 'read' and route_entry['required_mode'] == 'readonly',
)
expect(
    'the tool is not in the core set', not route_entry.get('hat_nhan') and not spec.get('hat_nhan')
)
reply = asyncio.run(route_entry['call']({'op': 'map'}))
expect(
    'the route entry replies (via a worker thread)', reply.startswith('Knowledge map:'), reply[:100]
)

import mcp_hub  # noqa: E402


def wiki_tool_reachable(mode, **options):
    """True when naota_wiki is offered directly or turns up through the tool search."""
    _tools, routes = asyncio.run(
        mcp_hub.discover_all(mode, vault_root=str(BRAIN), force_refresh=True, **options)
    )
    if 'naota_wiki' in routes:
        return True
    finder = routes.get('naota_search_tools')
    return bool(finder) and '"naota_wiki"' in str(asyncio.run(finder['call']({'query': 'wiki'})))


expect('owner chats can use naota_wiki', wiki_tool_reachable('full'))
expect('so can the read-only level', wiki_tool_reachable('suggest'))
expect('customer-facing bots cannot', not wiki_tool_reachable('full', for_bot=True))

import engine  # noqa: E402

expect(
    'API engines leave its output unclipped at 8,000 chars (the tool trims itself)',
    'naota_wiki' in engine.CAT_RONG,
)


def repo_text(relative):
    return (ROOT / relative).read_text(encoding='utf-8')


query_skill = repo_text('.claude/skills/query-wiki/SKILL.md')
expect(
    'the query-wiki skill tries naota_wiki before opening files',
    query_skill.index('naota_wiki') < query_skill.index('Không có tool `naota_wiki`'),
)
expect(
    'the lint-wiki skill begins with the map',
    'naota_wiki` op=map' in repo_text('.claude/skills/lint-wiki/SKILL.md'),
)
BANNED_DASHES = (chr(0x2014), chr(0x2013))  # em dash and en dash are banned in the repo
for relative in (
    'server/wiki_recall.py',
    '.claude/skills/query-wiki/SKILL.md',
    '.claude/skills/lint-wiki/SKILL.md',
):
    expect(
        f'{relative} has no em or en dash',
        not any(dash in repo_text(relative) for dash in BANNED_DASHES),
    )

index_engine.close()
print(f"\n{'ALL OK' if not failures else str(len(failures)) + ' FAIL'}")
sys.exit(1 if failures else 0)
