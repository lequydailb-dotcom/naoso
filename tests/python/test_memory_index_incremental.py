"""Version 6 of Naota Core's memory index only reprocesses files that actually changed.

    python -m pytest -q tests/python/test_memory_index_incremental.py

Before v6, saving one new memory re-read and re-chunked the whole brain and rebuilt the link
graph from scratch, and keyword lookups scanned the table with LIKE '%term%'. Now only changed
files are read and chunked, and keyword lookups use the full-text index, whose text is
normalised ("đ" is kept as "d").
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import os
import time

import memory_index
from memory_index import MemoryIndex


def fact_folder(vault):
    return vault / 'memory' / 'facts'


def save_fact(vault, slug, text):
    target = fact_folder(vault) / f'{slug}.md'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f'---\ntype: business\n---\n{text}\n', encoding='utf-8')


def customer_vault(tmp_path, how_many=200):
    """`how_many` customer notes plus one note holding the dealer price."""
    vault = tmp_path / 'brain'
    save_fact(vault, 'dai-ly', 'Giá đại lý nước mắm 40 độ đạm: 85.000đ một chai.')
    for number in range(how_many):
        district, combo = number % 12, number % 7
        line = f'Khách {number}: chị Lan {number} ở quận {district}, mua combo {combo}.'
        save_fact(vault, f'khach-{number}', line)
    return vault


def open_index(tmp_path):
    return MemoryIndex(tmp_path / 'state')


def excerpt_texts(lookup):
    return [record['excerpt'] for record in lookup.records]


def let_mtime_advance():
    # the index compares modification times, so give the clock a moment between writes
    time.sleep(0.01)


def stopwatch(work):
    begin = time.time()
    outcome = work()
    return outcome, time.time() - begin


def test_rebuild_touches_only_what_changed(tmp_path):
    vault = customer_vault(tmp_path)
    index = open_index(tmp_path)
    first = index.rebuild(vault)
    assert first['rebuilt'] and first['full'] and first['source_count'] == 201
    assert index.rebuild(vault)['rebuilt'] is False, 'nothing changed, nothing read'

    # An edited fact is the only file reprocessed, and its old wording is gone.
    let_mtime_advance()
    save_fact(vault, 'khach-5', 'Khách 5: chị Lan 5 đã chuyển sang quận 9, mua thùng 12 chai.')
    edited = index.rebuild(vault)
    assert edited['rebuilt'] and not edited['full']
    assert edited['changed_sources'] == 1 and edited['removed_sources'] == 0
    assert edited['source_count'] == 201

    hits = ' '.join(excerpt_texts(index.retrieve(vault, 'chị Lan 5 quận nào thùng 12 chai')))
    assert 'chuyển sang quận 9' in hits and 'Khách 5: chị Lan 5 ở quận 5' not in hits

    # A deleted fact takes its records with it.
    os.remove(fact_folder(vault) / 'khach-7.md')
    pruned = index.rebuild(vault)
    assert pruned['removed_sources'] == 1 and pruned['source_count'] == 200
    gone = index.retrieve(vault, 'chị Lan 7 combo')
    assert not any(record['content_ref'].endswith('khach-7.md') for record in gone.records)
    assert index.integrity_check(vault)['ok']


def test_new_mtime_same_content_is_not_rechunked(tmp_path):
    vault = customer_vault(tmp_path, 20)
    index = open_index(tmp_path)
    index.rebuild(vault)
    revision = index.integrity_check(vault)['revision']

    future = time.time() + 5
    os.utime(fact_folder(vault) / 'khach-3.md', (future, future))
    outcome = index.rebuild(vault)
    assert outcome['changed_sources'] == 0, 'a file touched but not changed is not re-chunked'
    assert index.integrity_check(vault)['revision'] == revision


def test_plain_d_finds_d_with_stroke(tmp_path):
    vault = customer_vault(tmp_path, 5)
    lookup = open_index(tmp_path).retrieve(vault, 'gia dai ly nuoc mam')
    assert any('85.000' in text for text in excerpt_texts(lookup)), "'dai ly' finds 'đại lý'"


def test_older_schema_forces_full_rebuild(tmp_path):
    vault = customer_vault(tmp_path, 5)
    index = open_index(tmp_path)
    index.rebuild(vault)

    # make the stored index claim it came from v5
    connection = index._conn()
    connection.execute("UPDATE index_meta SET schema_version='memory-index-v5'")
    connection.commit()

    outcome = index.rebuild(vault)
    assert outcome['full'] and outcome['source_count'] == 6
    assert memory_index.INDEX_SCHEMA_VERSION == 'memory-index-v6'


def test_big_brain_updates_and_searches_quickly(tmp_path):
    vault = customer_vault(tmp_path, 3000)
    index = open_index(tmp_path)
    _, whole_brain = stopwatch(lambda: index.rebuild(vault))

    let_mtime_advance()
    save_fact(vault, 'moi', 'Ghi nhớ mới: khách sỉ ở Đà Nẵng muốn giao hàng thứ bảy.')
    outcome, single_file = stopwatch(lambda: index.rebuild(vault))
    assert outcome['changed_sources'] == 1
    assert single_file < whole_brain / 3, (
        f'adding one memory took {single_file:.2f}s against {whole_brain:.2f}s '
        'for the whole brain'
    )

    lookup, lookup_time = stopwatch(lambda: index.retrieve(vault, 'khách sỉ Đà Nẵng giao thứ bảy'))
    assert lookup_time < 1.0
    assert any('Đà Nẵng' in text for text in excerpt_texts(lookup))
