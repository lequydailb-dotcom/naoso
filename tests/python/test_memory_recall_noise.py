"""Recall must stop replaying old chats, flagging fake conflicts and skipping secondary indexes.

    python -m pytest -q tests/python/test_memory_recall_noise.py

Four faults seen in a live brain, one section each below:
  1. Agent run logs: the logged task still carried the recall block and the UI-context block,
     and agents/<slug>/runs/*.md files were indexed as memories, so stale chat excerpts were
     served back as fresh recall.
  2. Conflicts: records were grouped by whatever preceded the first ":", so the template labels
     "**Vì sao:**" and "**Áp dụng:**" made any two facts look like they disagreed.
  3. always_on: a substring match on the path let "...-google-business-profile.md" claim a core
     slot every turn.
  5. learn and the curator only read MEMORY.md, so they re-added memories that a secondary index
     already listed.
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import os
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-memory-noise-'))

import memory_control  # noqa: E402
import memory_index  # noqa: E402
import memory_index_files  # noqa: E402
from capability_registry import brain_scope  # noqa: E402
from memory_index import MemoryIndex  # noqa: E402


def put(target: Path, content: str):
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding='utf-8')


def put_fact(vault: Path, slug: str, body: str, header='type: business'):
    put(vault / 'memory' / 'facts' / f'{slug}.md', f'---\n{header}\n---\n{body}')


def content_of(target: Path):
    return target.read_text(encoding='utf-8')


def stored_refs(tmp_path, vault, core_only=False):
    """Every content_ref the on-disk index keeps for this vault (optionally only core ones)."""
    query = 'SELECT content_ref FROM memory_records WHERE scope=?'
    if core_only:
        query += ' AND always_on=1'
    connection = sqlite3.connect(tmp_path / 'state' / 'memory_index.db')
    return {ref for (ref,) in connection.execute(query, (brain_scope(vault),))}


def fresh_index(tmp_path):
    return MemoryIndex(tmp_path / 'state')


# 1. Run logs are history, not memory; the logged task is the bare request.


def test_run_logs_stay_out_of_the_index(tmp_path):
    vault = tmp_path / 'b'
    sales_agent = vault / 'memory' / 'agents' / 'sales'
    put(sales_agent / 'MEMORY.md', '## Bài học (tự học)\n- Báo giá kèm phí ship.\n')
    put(
        sales_agent / 'runs' / '2026-10-23.md',
        '\n## 09:00\n**Task:** giá bán bao nhiêu\n\n**Kết quả:** Giá bán: 99 nghìn một hộp.\n',
    )
    put_fact(vault, 'gia-ban', '- Giá bán: 120 nghìn một hộp.\n')

    fresh_index(tmp_path).rebuild(vault)
    refs = stored_refs(tmp_path, vault)

    assert 'memory/facts/gia-ban.md' in refs
    assert not any('/runs/' in ref for ref in refs), refs
    agent_memory_kept = 'memory/agents/sales/MEMORY.md' in refs
    assert agent_memory_kept, "the agent's own memory (lessons, rules) stays indexed"


def test_run_log_detection_by_path():
    looks_like_run_log = memory_index._is_agent_run_log
    assert looks_like_run_log('agents/sales/runs/2026-10-23.md')
    assert not looks_like_run_log('agents/sales/MEMORY.md')
    assert not looks_like_run_log('facts/runs.md')


def test_logged_task_is_the_bare_request():
    from chat_recall import block as recall_block
    from main import _agent_run_task_text as strip_blocks

    ask = 'Soạn báo giá cho khách sỉ'
    ui_context = '[NGỮ CẢNH GIAO DIỆN: trang=chat]\n\n'
    recalled = recall_block([{'title': 'chat cũ', 'snippet': 'giá sỉ là 90 nghìn'}])

    assert strip_blocks(recalled + ui_context + ask) == ask
    assert strip_blocks(ui_context + ask) == ask
    assert strip_blocks(ask) == ask
    # a workflow step prompt carries no injected block and must come back as it was
    assert strip_blocks('Bước 2: tổng hợp') == 'Bước 2: tổng hợp'


# 2. A shared template label does not make two facts about the same subject.


def test_template_labels_are_not_subjects(tmp_path):
    vault = tmp_path / 'b'
    decisions = {
        'kiem-chung': (
            '# Kiểm chứng trước khi nói\n\n**Vì sao:** chủ bị báo sai số một lần nên mọi số phải '
            'kiểm chứng với MCP trước khi nói ra.\n'
        ),
        'danh-gia-google': (
            '# Trả lời đánh giá Google\n\n**Vì sao:** khách đọc câu trả lời đánh giá trước khi '
            'ghé tiệm nên phải trả lời đánh giá trong ngày.\n'
        ),
    }
    for slug, body in decisions.items():
        put_fact(vault, slug, body, header='type: decision')

    found = fresh_index(tmp_path).retrieve(vault, 'vì sao phải kiểm chứng và trả lời đánh giá')

    assert len(found.records) >= 2, found.records
    assert not found.conflicts, found.conflicts


def test_same_subject_different_value_conflicts(tmp_path):
    vault = tmp_path / 'b'
    for slug, price in (('gia-a', '120'), ('gia-b', '150')):
        put_fact(vault, slug, f'- Giá hộp quà: {price} nghìn.\n')
    found = fresh_index(tmp_path).retrieve(vault, 'giá hộp quà bao nhiêu')
    canary = 'CANARY: two files giving the same subject different values is still a conflict'
    assert found.conflicts, canary


# 3. always_on looks at whole path segments.

CORE_PATHS = (
    'memory/identity.md',
    'memory/facts/profile-chu-shop.md',
    'memory/profile/ten.md',
    'memory/core-facts.md',
)


def test_core_paths_match_whole_segments():
    is_core = memory_index._always_on_path
    for core in CORE_PATHS:
        assert is_core(core)
    assert not is_core('memory/facts/reference-naota-google-business-profile.md')
    assert not is_core('memory/facts/identityless.md')


def test_always_on_frontmatter_marks_core(tmp_path):
    vault = tmp_path / 'b'
    put_fact(vault, 'google-business-profile', '- GBP: chưa có quyền.\n')
    put_fact(vault, 'x', '- Tên chủ: Bình, bán đồ gốm.\n', header='always_on: true')
    fresh_index(tmp_path).rebuild(vault)
    core = stored_refs(tmp_path, vault, core_only=True)
    assert core == {'memory/facts/x.md'}, core


# 5. Secondary indexes count as places a memory is already listed.

INDEX_FILES = {
    'MEMORY.md': '# Bộ nhớ\n- [Lõi](facts/loi.md) - điều cốt lõi\n',
    'muc-luc-thuong-hieu.md': '# Mục lục thương hiệu\n- [Màu thương hiệu](facts/mau.md) - cam đất\n',
    'tang-phu.md': '---\ntype: index\n---\n- [Giờ mở cửa](facts/gio.md) - 8h-22h\n',
    # a user note that happens to hold a link is not an index
    'ghi-chu.md': '---\ntype: user\n---\n- [Không phải mục lục](facts/khac.md)\n',
}
FACT_SLUGS = ('loi', 'mau', 'gio', 'khac', 'moi')


def memory_with_side_indexes(tmp_path):
    """The memory folder of a vault that has MEMORY.md, two side indexes and one plain note."""
    folder = tmp_path / 'b' / 'memory'
    for name, content in INDEX_FILES.items():
        put(folder / name, content)
    for slug in FACT_SLUGS:
        put(folder / 'facts' / f'{slug}.md', f'---\ntype: business\n---\n- {slug}\n')
    return folder


def learn_stub(folder, **extra):
    """Just enough of LearnFeature's `self` for its index helpers to run."""
    return SimpleNamespace(deps=SimpleNamespace(brain_memory_dir=lambda _brain: folder, **extra))


def test_side_indexes_are_found(tmp_path):
    folder = memory_with_side_indexes(tmp_path)
    found = [entry.name for entry in memory_index_files.secondary_indexes(folder)]
    assert found == ['muc-luc-thuong-hieu.md', 'tang-phu.md'], found
    assert memory_index_files.listed(folder, 'mau')
    assert memory_index_files.listed(folder, 'gio')
    assert not memory_index_files.listed(folder, 'khac')


def test_titles_read_from_all_indexes(tmp_path):
    by_slug = memory_control._index_titles(memory_with_side_indexes(tmp_path))
    expected = {'mau': 'Màu thương hiệu', 'gio': 'Giờ mở cửa', 'loi': 'Lõi'}
    assert all(by_slug.get(slug) == title for slug, title in expected.items())


def test_learn_skips_memories_listed_elsewhere(tmp_path):
    from learn import LearnFeature

    folder = memory_with_side_indexes(tmp_path)
    main_index = folder / 'MEMORY.md'
    stub = learn_stub(
        folder,
        atomic_write_text=lambda target, text: Path(target).write_text(text, encoding='utf-8'),
    )
    merge = LearnFeature._merge_memory_index
    untouched = content_of(main_index)

    merge(stub, 'b', 'mau', 'Màu thương hiệu', 'cam đất', [], tmp_path / 'b')
    assert content_of(main_index) == untouched, 'a memory in a secondary index is not re-added'

    merge(stub, 'b', 'moi', 'Mới', 'chưa có ở đâu', [], tmp_path / 'b')
    canary = 'CANARY: an unlisted memory is still added'
    assert 'facts/moi.md' in content_of(main_index), canary


def test_learn_prompt_sees_all_indexes(tmp_path):
    from learn import LearnFeature

    stub = learn_stub(memory_with_side_indexes(tmp_path))
    stub.MEMORY_INDEX_PROMPT_MAX = 16000
    prompt_index = LearnFeature._read_memory_index(stub, 'b')
    assert all(f'facts/{slug}.md' in prompt_index for slug in ('loi', 'mau', 'gio'))


def test_index_schema_moved_past_v3():
    current = memory_index.INDEX_SCHEMA_VERSION
    assert current != 'memory-index-v3', 'old indexes must rebuild with the new rules'
