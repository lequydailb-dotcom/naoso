"""Two brains that share the very same memory files must each get a working memory index.
Run it alone with `python tests/run.py memory_index_hai_brain`.

What broke in the field: Brain Default and a second brain both held
`memory/facts/cach-lam-viec-chuan.md` plus the matching line in `memory/MEMORY.md`. The
record_id used to be a hash of path, line and text only, with no brain scope mixed in, while
memory_records keys its rows on record_id. Rebuilding the second brain cleared that brain's
rows and then tried to insert ids still held by the first brain, which ended in
`sqlite3.IntegrityError: UNIQUE constraint failed: memory_records.record_id`.

From then on the cheap memory path of the second brain failed quietly on every turn, and the
only escape was renaming the file in one of the brains. The tests pin three outcomes: both
brains index fine, the always_on lookup of a scope sees only its own rows, and an index written
by the v2 schema is rebuilt on its own.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from capability_registry import brain_scope
from memory_index import INDEX_SCHEMA_VERSION, MemoryIndex

SHARED_FACT_PATH = 'memory/facts/cach-lam-viec-chuan.md'
SHARED_FACT_TEXT = (
    '---\ntype: preference\nalways_on: true\n---\n'
    '- Cách làm việc chuẩn: báo cáo ngắn gọn, số thật từ MCP, luôn so với kỳ trước.\n'
)
SHARED_MEMORY_INDEX = (
    '# Bộ nhớ\n'
    '- [Cách làm việc chuẩn](facts/cach-lam-viec-chuan.md) - báo cáo ngắn, số thật, so kỳ trước\n'
)
TWO_BRAINS = ('brain-default', 'japan-vip-content')
OLD_SCHEMA = 'memory-index-v2'


def brain_with_shared_memory(parent: Path, name: str) -> Path:
    """Create one brain carrying the exact files that used to collide."""
    brain_dir = parent / name
    for relative, body in (
        ('memory/MEMORY.md', SHARED_MEMORY_INDEX),
        (SHARED_FACT_PATH, SHARED_FACT_TEXT),
    ):
        target = brain_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding='utf-8')
    return brain_dir


def both_brains(parent: Path):
    return [brain_with_shared_memory(parent, name) for name in TWO_BRAINS]


def index_database(tmp_path):
    return closing(sqlite3.connect(tmp_path / 'state' / 'memory_index.db'))


def ids_in_scope(connection, scope: str) -> set[str]:
    query = 'SELECT record_id FROM memory_records WHERE scope=?'
    return {record_id for (record_id,) in connection.execute(query, (scope,))}


def test_identical_memory_in_two_brains_indexes_in_both(tmp_path):
    first_brain, second_brain = both_brains(tmp_path)
    index = MemoryIndex(tmp_path / 'state')

    first_result = index.rebuild(first_brain)
    # The second rebuild is the one that raised IntegrityError before the fix.
    second_result = index.rebuild(second_brain)
    assert first_result['rebuilt'] is True and second_result['rebuilt'] is True
    assert first_result['record_count'] == second_result['record_count'] >= 2

    # Indexing the second brain left the first brain's rows intact and current.
    assert index.rebuild(first_brain)['rebuilt'] is False
    assert index.integrity_check(first_brain)['ok'] is True
    assert index.integrity_check(second_brain)['ok'] is True

    with index_database(tmp_path) as connection:
        first_ids = ids_in_scope(connection, brain_scope(first_brain))
        second_ids = ids_in_scope(connection, brain_scope(second_brain))
        assert len(first_ids) == first_result['record_count']
        assert len(second_ids) == second_result['record_count']
        assert first_ids.isdisjoint(
            second_ids
        ), 'cùng nội dung ở hai brain phải là hai bản ghi khác id'
        if index._fts:
            (fts_total,) = connection.execute('SELECT COUNT(*) FROM memory_records_fts').fetchone()
            assert fts_total == len(first_ids) + len(second_ids)


def test_always_on_lookup_stays_inside_its_own_scope(tmp_path):
    brains = both_brains(tmp_path)
    index = MemoryIndex(tmp_path / 'state')
    for brain_dir in brains:
        index.rebuild(brain_dir)

    with index_database(tmp_path) as connection:
        for brain_dir in brains:
            own_scope = brain_scope(brain_dir)
            pinned = connection.execute(
                'SELECT scope,content_ref FROM memory_records WHERE scope=? AND always_on=1',
                (own_scope,),
            ).fetchall()
            assert [scope for scope, _ref in pinned] == [own_scope]
            assert pinned[0][1] == SHARED_FACT_PATH

            answer = index.retrieve(brain_dir, 'Cách làm việc chuẩn của mình là gì?')
            assert 'identity_core' in answer.stages
            assert answer.records
            assert {record['scope'] for record in answer.records} == {own_scope}
            assert any(
                SHARED_FACT_PATH in ref
                for record in answer.records
                for ref in record['source_refs']
            )


def test_index_from_the_v2_schema_rebuilds_after_upgrade(tmp_path):
    # record_id is derived differently now, so an index from the old code has to be rebuilt
    # even though no file changed. schema_version drives that, and this pins that it moved.
    brain_dir = brain_with_shared_memory(tmp_path, TWO_BRAINS[0])
    index = MemoryIndex(tmp_path / 'state')
    assert index.rebuild(brain_dir)['rebuilt'] is True
    assert index.rebuild(brain_dir)['rebuilt'] is False
    index.close()

    with index_database(tmp_path) as connection:
        connection.execute("UPDATE index_meta SET schema_version='memory-index-v2'")
        connection.commit()

    assert INDEX_SCHEMA_VERSION != OLD_SCHEMA
    assert MemoryIndex(tmp_path / 'state').rebuild(brain_dir)['rebuilt'] is True


if __name__ == '__main__':
    # CI starts every test file as a script. Without handing over to pytest here the file would
    # only define functions and exit 0, a green result that never ran one assertion. pytest is
    # already imported at the top, so a missing install fails loudly instead of passing.
    sys.exit(pytest.main([__file__, '-q']))
