"""Two brains holding byte-identical memory files can both build a memory index.

    python tests/run.py memory_index_hai_brain

The real failure: Brain Default and a second brain both carried
`memory/facts/cach-lam-viec-chuan.md` and the same line in `memory/MEMORY.md`. A record_id
was a hash of (relative path | line | content) with no scope in it, yet memory_records uses
record_id as its primary key. When the second brain rebuilt, it deleted the old rows of its
OWN scope and inserted, colliding with the identical id still owned by the first brain:
`sqlite3.IntegrityError: UNIQUE constraint failed: memory_records.record_id`.

The cheap-path memory source of that brain then failed on every turn, silently. The only
workaround was renaming the file in one brain, which treated shared memory as a bug. The
tests below lock in three things: both brains build, an always_on lookup per scope returns
only that scope's rows, and an index left over from v2 rebuilds itself.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sqlite3
from pathlib import Path

import pytest

from capability_registry import brain_scope
from memory_index import INDEX_SCHEMA_VERSION, MemoryIndex

FACT_MD = (
    '---\ntype: preference\nalways_on: true\n---\n'
    '- Cách làm việc chuẩn: báo cáo ngắn gọn, số thật từ MCP, luôn so với kỳ trước.\n'
)
MEMORY_MD = (
    '# Bộ nhớ\n'
    '- [Cách làm việc chuẩn](facts/cach-lam-viec-chuan.md) - báo cáo ngắn, số thật, so kỳ trước\n'
)
FACT_REL = 'memory/facts/cach-lam-viec-chuan.md'
BRAIN_NAMES = ('brain-default', 'japan-vip-content')


def write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def make_brain(root: Path, name: str) -> Path:
    """A brain with the shared memory files: exactly the setup that used to crash."""
    brain = root / name
    write_text(brain / 'memory' / 'MEMORY.md', MEMORY_MD)
    write_text(brain / FACT_REL, FACT_MD)
    return brain


def make_two_brains(root: Path):
    return tuple(make_brain(root, name) for name in BRAIN_NAMES)


def open_index_db(tmp_path) -> sqlite3.Connection:
    return sqlite3.connect(tmp_path / 'state' / 'memory_index.db')


def record_ids(db: sqlite3.Connection, scope: str) -> set[str]:
    rows = db.execute('SELECT record_id FROM memory_records WHERE scope=?', (scope,))
    return {row[0] for row in rows}


def test_hai_brain_giong_het_cung_dung_duoc_chi_muc(tmp_path):
    first, second = make_two_brains(tmp_path)
    index = MemoryIndex(tmp_path / 'state')

    first_build = index.rebuild(first)
    second_build = index.rebuild(second)  # before the fix this raised IntegrityError
    assert first_build['rebuilt'] is True and second_build['rebuilt'] is True
    assert first_build['record_count'] == second_build['record_count'] >= 2

    # Building the second brain must not have removed or overwritten the first one.
    assert index.rebuild(first)['rebuilt'] is False
    assert index.integrity_check(first)['ok'] is True
    assert index.integrity_check(second)['ok'] is True

    db = open_index_db(tmp_path)
    first_ids = record_ids(db, brain_scope(first))
    second_ids = record_ids(db, brain_scope(second))
    assert len(first_ids) == first_build['record_count']
    assert len(second_ids) == second_build['record_count']
    assert first_ids.isdisjoint(second_ids), 'cùng nội dung ở hai brain phải là hai bản ghi khác id'
    if index._fts:
        fts_rows = db.execute('SELECT COUNT(*) FROM memory_records_fts').fetchone()[0]
        assert fts_rows == len(first_ids) + len(second_ids)
    db.close()


def test_always_on_cua_moi_scope_chi_tra_ban_ghi_cua_scope_do(tmp_path):
    brains = make_two_brains(tmp_path)
    index = MemoryIndex(tmp_path / 'state')
    for brain in brains:
        index.rebuild(brain)

    db = open_index_db(tmp_path)
    for brain in brains:
        scope = brain_scope(brain)
        always_on_rows = db.execute(
            'SELECT scope,content_ref FROM memory_records WHERE scope=? AND always_on=1',
            (scope,),
        ).fetchall()
        assert [row_scope for row_scope, _ in always_on_rows] == [scope]
        assert always_on_rows[0][1] == FACT_REL

        found = index.retrieve(brain, 'Cách làm việc chuẩn của mình là gì?')
        assert 'identity_core' in found.stages
        assert found.records
        assert {record['scope'] for record in found.records} == {scope}
        assert any(FACT_REL in ref for record in found.records for ref in record['source_refs'])
    db.close()


def test_chi_muc_cu_v2_tu_dung_lai_khi_len_ban_moi(tmp_path):
    # The fix changed how record_id is derived, so an index built by the old code must be
    # rebuilt even when no file changed. That is driven by schema_version; this test pins
    # that the version number really moved on.
    brain = make_brain(tmp_path, BRAIN_NAMES[0])
    index = MemoryIndex(tmp_path / 'state')
    assert index.rebuild(brain)['rebuilt'] is True
    assert index.rebuild(brain)['rebuilt'] is False
    index.close()

    db = open_index_db(tmp_path)
    db.execute("UPDATE index_meta SET schema_version='memory-index-v2'")
    db.commit()
    db.close()

    assert INDEX_SCHEMA_VERSION != 'memory-index-v2'
    reopened = MemoryIndex(tmp_path / 'state')
    assert reopened.rebuild(brain)['rebuilt'] is True


if __name__ == '__main__':
    # CI runs each file as a plain script, not through pytest. Without this block the file
    # would only define functions and exit 0: green without a single assertion executed.
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
