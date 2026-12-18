"""Memory recall no longer echoes old chats, invents conflicts, or ignores secondary indexes.

    python tests/run.py memory_recall_noise

Problems found in a real brain:
  1. _log_agent_run saved the task with the recall block and the UI-context block still in
     front, and the memory index treated agents/<slug>/runs/*.md as memories, so old chat
     excerpts came back as if they were fresh recalls.
  2. The conflict check grouped records by the text before the first ":", so the template
     lines "**Vì sao:**" and "**Áp dụng:**" made any two recalled facts look contradictory.
  3. always_on matched any substring of the path, so "...-google-business-profile.md" took a
     core slot on every turn.
  5. learn and the curator only knew MEMORY.md and appended duplicates of memories already
     listed in a secondary index.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-memory-noise-'))

from capability_registry import brain_scope  # noqa: E402
import memory_index  # noqa: E402
from memory_index import MemoryIndex  # noqa: E402
import memory_index_files  # noqa: E402
import memory_control  # noqa: E402


def write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def write_fact(brain: Path, slug: str, body: str, header='type: business'):
    write_text(brain / 'memory' / 'facts' / f'{slug}.md', f'---\n{header}\n---\n{body}')


def indexed_refs(tmp_path, brain, only_always_on=False):
    """content_ref of every record the index holds for `brain`."""
    db = sqlite3.connect(tmp_path / 'state' / 'memory_index.db')
    sql = 'SELECT content_ref FROM memory_records WHERE scope=?'
    if only_always_on:
        sql += ' AND always_on=1'
    return {row[0] for row in db.execute(sql, (brain_scope(brain),))}


def read(path: Path):
    return path.read_text(encoding='utf-8')


# ---- 1. Agent run logs are not memory, and are logged without the injected blocks ----------
def test_agent_run_logs_are_not_memory(tmp_path):
    brain = tmp_path / 'b'
    write_fact(brain, 'gia-ban', '- Giá bán: 120 nghìn một hộp.\n')
    agent_dir = brain / 'memory' / 'agents' / 'sales'
    write_text(
        agent_dir / 'runs' / '2026-10-23.md',
        '\n## 09:00\n**Task:** giá bán bao nhiêu\n\n**Kết quả:** Giá bán: 99 nghìn một hộp.\n',
    )
    write_text(agent_dir / 'MEMORY.md', '## Bài học (tự học)\n- Báo giá kèm phí ship.\n')

    MemoryIndex(tmp_path / 'state').rebuild(brain)
    refs = indexed_refs(tmp_path, brain)
    assert 'memory/facts/gia-ban.md' in refs
    assert not any('/runs/' in ref for ref in refs), refs
    assert (
        'memory/agents/sales/MEMORY.md' in refs
    ), "the agent's own memory (lessons, rules) stays indexed"


def test_run_log_path_rule():
    is_run_log = memory_index._is_agent_run_log
    assert is_run_log('agents/sales/runs/2026-10-23.md')
    assert not is_run_log('agents/sales/MEMORY.md')
    assert not is_run_log('facts/runs.md')


def test_run_log_task_drops_injected_blocks():
    import main
    import chat_recall

    request = 'Soạn báo giá cho khách sỉ'
    recall_block = chat_recall.block([{'title': 'chat cũ', 'snippet': 'giá sỉ là 90 nghìn'}])
    ui_block = '[NGỮ CẢNH GIAO DIỆN: trang=chat]\n\n'
    task_text = main._agent_run_task_text
    assert task_text(recall_block + ui_block + request) == request
    assert task_text(ui_block + request) == request
    assert task_text(request) == request
    # A workflow step prompt without any injected block is kept unchanged.
    assert task_text('Bước 2: tổng hợp') == 'Bước 2: tổng hợp'


# ---- 2. Template labels are not a subject --------------------------------------------------
def test_generic_labels_do_not_make_conflicts(tmp_path):
    brain = tmp_path / 'b'
    write_fact(
        brain,
        'kiem-chung',
        '# Kiểm chứng trước khi nói\n\n**Vì sao:** chủ bị báo sai số một lần nên mọi số phải '
        'kiểm chứng với MCP trước khi nói ra.\n',
        header='type: decision',
    )
    write_fact(
        brain,
        'danh-gia-google',
        '# Trả lời đánh giá Google\n\n**Vì sao:** khách đọc câu trả lời đánh giá trước khi '
        'ghé tiệm nên phải trả lời đánh giá trong ngày.\n',
        header='type: decision',
    )
    found = MemoryIndex(tmp_path / 'state').retrieve(
        brain, 'vì sao phải kiểm chứng và trả lời đánh giá'
    )
    assert len(found.records) >= 2, found.records
    assert not found.conflicts, found.conflicts


def test_real_subjects_still_conflict(tmp_path):
    brain = tmp_path / 'b'
    write_fact(brain, 'gia-a', '- Giá hộp quà: 120 nghìn.\n')
    write_fact(brain, 'gia-b', '- Giá hộp quà: 150 nghìn.\n')
    found = MemoryIndex(tmp_path / 'state').retrieve(brain, 'giá hộp quà bao nhiêu')
    assert (
        found.conflicts
    ), 'CANARY: two files giving the same subject different values is still a conflict'


# ---- 3. always_on matches whole path segments, not substrings ------------------------------
def test_always_on_path_rule():
    always_on = memory_index._always_on_path
    for core_path in (
        'memory/identity.md',
        'memory/facts/profile-chu-shop.md',
        'memory/profile/ten.md',
        'memory/core-facts.md',
    ):
        assert always_on(core_path)
    assert not always_on('memory/facts/reference-naota-google-business-profile.md')
    assert not always_on('memory/facts/identityless.md')


def test_frontmatter_always_on_still_works(tmp_path):
    brain = tmp_path / 'b'
    write_fact(brain, 'x', '- Tên chủ: Bình, bán đồ gốm.\n', header='always_on: true')
    write_fact(brain, 'google-business-profile', '- GBP: chưa có quyền.\n')
    MemoryIndex(tmp_path / 'state').rebuild(brain)
    core_refs = indexed_refs(tmp_path, brain, only_always_on=True)
    assert core_refs == {'memory/facts/x.md'}, core_refs


# ---- 5. Secondary indexes ------------------------------------------------------------------
def brain_with_secondary_indexes(tmp_path):
    """MEMORY.md plus two secondary indexes, one non-index note, and five fact files."""
    memory_dir = tmp_path / 'b' / 'memory'
    write_text(memory_dir / 'MEMORY.md', '# Bộ nhớ\n- [Lõi](facts/loi.md) - điều cốt lõi\n')
    write_text(
        memory_dir / 'muc-luc-thuong-hieu.md',
        '# Mục lục thương hiệu\n- [Màu thương hiệu](facts/mau.md) - cam đất\n',
    )
    write_text(
        memory_dir / 'tang-phu.md',
        '---\ntype: index\n---\n- [Giờ mở cửa](facts/gio.md) - 8h-22h\n',
    )
    write_text(
        memory_dir / 'ghi-chu.md',
        '---\ntype: user\n---\n- [Không phải mục lục](facts/khac.md)\n',
    )
    for slug in ('loi', 'mau', 'gio', 'khac', 'moi'):
        write_text(
            memory_dir / 'facts' / f'{slug}.md', '---\ntype: business\n---\n- ' + slug + '\n'
        )
    return memory_dir


def test_secondary_index_detection(tmp_path):
    memory_dir = brain_with_secondary_indexes(tmp_path)
    names = [path.name for path in memory_index_files.secondary_indexes(memory_dir)]
    assert names == ['muc-luc-thuong-hieu.md', 'tang-phu.md'], names
    assert memory_index_files.listed(memory_dir, 'mau')
    assert memory_index_files.listed(memory_dir, 'gio')
    assert not memory_index_files.listed(memory_dir, 'khac')


def test_titles_come_from_every_index(tmp_path):
    titles = memory_control._index_titles(brain_with_secondary_indexes(tmp_path))
    assert (
        titles.get('mau') == 'Màu thương hiệu'
        and titles.get('gio') == 'Giờ mở cửa'
        and titles.get('loi') == 'Lõi'
    )


def test_learn_does_not_duplicate_into_memory_md(tmp_path):
    import learn

    memory_dir = brain_with_secondary_indexes(tmp_path)
    memory_md = memory_dir / 'MEMORY.md'

    def write_file(path, text):
        Path(path).write_text(text, encoding='utf-8')

    feature_stub = SimpleNamespace(
        deps=SimpleNamespace(brain_memory_dir=lambda b: memory_dir, atomic_write_text=write_file)
    )
    merge_index = learn.LearnFeature._merge_memory_index
    before = read(memory_md)

    merge_index(feature_stub, 'b', 'mau', 'Màu thương hiệu', 'cam đất', [], tmp_path / 'b')
    assert read(memory_md) == before, 'a memory in a secondary index is not re-added'

    merge_index(feature_stub, 'b', 'moi', 'Mới', 'chưa có ở đâu', [], tmp_path / 'b')
    assert 'facts/moi.md' in read(memory_md), 'CANARY: an unlisted memory is still added'


def test_learn_prompt_index_reads_every_index(tmp_path):
    import learn

    memory_dir = brain_with_secondary_indexes(tmp_path)
    feature_stub = SimpleNamespace(
        deps=SimpleNamespace(brain_memory_dir=lambda b: memory_dir),
        MEMORY_INDEX_PROMPT_MAX=16000,
    )
    index_text = learn.LearnFeature._read_memory_index(feature_stub, 'b')
    assert all(f'facts/{slug}.md' in index_text for slug in ('loi', 'mau', 'gio'))


def test_schema_version_bumped():
    assert (
        memory_index.INDEX_SCHEMA_VERSION != 'memory-index-v3'
    ), 'old indexes must rebuild with the new rules'
