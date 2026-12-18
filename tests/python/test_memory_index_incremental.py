"""Naota Core's memory index (v6) only redoes the work for files that changed.

    python -m pytest tests/python/test_memory_index_incremental.py

Up to v5, adding a single memory file meant re-reading and re-chunking every file in the
brain plus rebuilding the full link graph, and keyword search walked the whole table with
LIKE '%term%'. v6 reads and chunks only what changed, and keyword search goes through the
full-text index, which stores normalised text (so "đ" is stored as "d").
"""

from _paths import ROOT, SERVER  # noqa: F401

import os
import time

import memory_index
from memory_index import MemoryIndex


def facts_dir(brain):
    return brain / 'memory' / 'facts'


def write_fact(brain, slug, body):
    folder = facts_dir(brain)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f'{slug}.md').write_text(f'---\ntype: business\n---\n{body}\n', encoding='utf-8')


def make_brain(tmp_path, customers=200):
    """A brain with `customers` customer facts plus one dealer-price fact."""
    brain = tmp_path / 'brain'
    for n in range(customers):
        write_fact(
            brain,
            f'khach-{n}',
            f'Khách {n}: chị Lan {n} ở quận {n % 12}, mua combo {n % 7}.',
        )
    write_fact(brain, 'dai-ly', 'Giá đại lý nước mắm 40 độ đạm: 85.000đ một chai.')
    return brain


def new_index(tmp_path):
    return MemoryIndex(tmp_path / 'state')


def excerpts(found):
    return [record['excerpt'] for record in found.records]


def timed(action):
    started = time.time()
    result = action()
    return result, time.time() - started


def test_only_changed_files_are_rebuilt(tmp_path):
    brain = make_brain(tmp_path)
    index = new_index(tmp_path)
    initial = index.rebuild(brain)
    assert initial['rebuilt'] and initial['full'] and initial['source_count'] == 201
    assert index.rebuild(brain)['rebuilt'] is False, 'nothing changed, nothing read'

    # Edit one fact: only that file is reprocessed and the old text disappears.
    time.sleep(0.01)
    write_fact(brain, 'khach-5', 'Khách 5: chị Lan 5 đã chuyển sang quận 9, mua thùng 12 chai.')
    after_edit = index.rebuild(brain)
    assert after_edit['rebuilt'] and not after_edit['full']
    assert after_edit['changed_sources'] == 1 and after_edit['removed_sources'] == 0
    assert after_edit['source_count'] == 201

    joined = ' '.join(excerpts(index.retrieve(brain, 'chị Lan 5 quận nào thùng 12 chai')))
    assert 'chuyển sang quận 9' in joined and 'Khách 5: chị Lan 5 ở quận 5' not in joined

    # Delete one fact: its records leave the index.
    os.remove(facts_dir(brain) / 'khach-7.md')
    after_delete = index.rebuild(brain)
    assert after_delete['removed_sources'] == 1 and after_delete['source_count'] == 200
    lookup = index.retrieve(brain, 'chị Lan 7 combo')
    assert not any(record['content_ref'].endswith('khach-7.md') for record in lookup.records)
    assert index.integrity_check(brain)['ok']


def test_touch_without_change_keeps_records(tmp_path):
    brain = make_brain(tmp_path, 20)
    index = new_index(tmp_path)
    index.rebuild(brain)
    revision_before = index.integrity_check(brain)['revision']

    later = time.time() + 5
    os.utime(facts_dir(brain) / 'khach-3.md', (later, later))
    result = index.rebuild(brain)
    assert result['changed_sources'] == 0, 'a file touched but not changed is not re-chunked'
    assert index.integrity_check(brain)['revision'] == revision_before


def test_unaccented_query_matches_d_with_stroke(tmp_path):
    brain = make_brain(tmp_path, 5)
    found = new_index(tmp_path).retrieve(brain, 'gia dai ly nuoc mam')
    assert any('85.000' in text for text in excerpts(found)), "'dai ly' finds 'đại lý'"


def test_schema_upgrade_rebuilds_everything(tmp_path):
    brain = make_brain(tmp_path, 5)
    index = new_index(tmp_path)
    index.rebuild(brain)

    # Pretend the stored index was written by the previous schema.
    db = index._conn()
    db.execute("UPDATE index_meta SET schema_version='memory-index-v5'")
    db.commit()

    result = index.rebuild(brain)
    assert result['full'] and result['source_count'] == 6
    assert memory_index.INDEX_SCHEMA_VERSION == 'memory-index-v6'


def test_large_memory_stays_fast(tmp_path):
    brain = make_brain(tmp_path, 3000)
    index = new_index(tmp_path)
    _, full_build_secs = timed(lambda: index.rebuild(brain))

    time.sleep(0.01)
    write_fact(brain, 'moi', 'Ghi nhớ mới: khách sỉ ở Đà Nẵng muốn giao hàng thứ bảy.')
    result, one_file_secs = timed(lambda: index.rebuild(brain))
    assert result['changed_sources'] == 1
    assert one_file_secs < full_build_secs / 3, (
        f'adding one memory took {one_file_secs:.2f}s against {full_build_secs:.2f}s '
        'for the whole brain'
    )

    found, search_secs = timed(lambda: index.retrieve(brain, 'khách sỉ Đà Nẵng giao thứ bảy'))
    assert search_secs < 1.0
    assert any('Đà Nẵng' in text for text in excerpts(found))
