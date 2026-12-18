"""The curator tidies MEMORY.md by removing index lines that no longer earn their place.

Why this matters most for keeping knowledge clean: MEMORY.md is loaded before EVERY
question. learn's `supersedes` branch already stamps `superseded_by:` on the old fact, but
nobody removed its index line, so retired information kept flowing into every turn and
kept using up the ~150 line budget.

Two kinds of line are removed, each backed by hard evidence: a fact that has been
superseded, and a line pointing at a file that no longer exists. Lines are deliberately
NOT removed by AGE: "the owner makes traditional fish sauce" is still true ten years on,
the same one-way reasoning `skill_usage` follows.

Fact files themselves are never deleted; only their index line goes.
"""

import _paths  # noqa: F401

from pathlib import Path

from learn import LearnDeps, LearnFeature, _da_bi_thay


def _write(path, text) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def _feature(tmp_path):
    deps = LearnDeps(
        aux_model=lambda: None,
        atomic_write_text=_write,
        brain_memory_dir=lambda b: tmp_path / 'memory',
        brain_root=lambda b: str(tmp_path),
        build_system_prompt=lambda b: '',
        readonly_tools=['Read'],
        resolve_subfolder=lambda a, b, c: str(tmp_path / 'Wiki'),
        sessions_store=None,
        state_dir=tmp_path,
    )
    return LearnFeature(deps)


def _fact_path(tmp_path, slug):
    return tmp_path / 'memory' / 'facts' / f'{slug}.md'


def _fact(tmp_path, slug, superseded_by='') -> None:
    replaced_line = f'superseded_by: {superseded_by}\n' if superseded_by else ''
    frontmatter = f'---\ntype: business\ncreated: 2026-01-01\n{replaced_line}---\n'
    _write(_fact_path(tmp_path, slug), frontmatter + 'Nội dung.\n')


def _index(tmp_path, *lines):
    index_path = tmp_path / 'memory' / 'MEMORY.md'
    _write(index_path, '# Ký ức\n\n' + '\n'.join(lines) + '\n')
    return index_path


def _old_and_new_price(tmp_path):
    _fact(tmp_path, 'gia-cu', superseded_by='gia-moi')
    _fact(tmp_path, 'gia-moi')


def _text(path):
    return path.read_text(encoding='utf-8')


# Recognising a superseded fact.


def test_detects_superseded_fact(tmp_path) -> None:
    _old_and_new_price(tmp_path)
    assert _da_bi_thay(_fact_path(tmp_path, 'gia-cu'))
    assert not _da_bi_thay(_fact_path(tmp_path, 'gia-moi'))


def test_empty_superseded_by_is_not_superseded(tmp_path) -> None:
    """The key is present but blank, so nothing has replaced this fact yet."""
    _fact(tmp_path, 'a', superseded_by='""')
    assert not _da_bi_thay(_fact_path(tmp_path, 'a'))


def test_missing_or_broken_file_returns_false_without_raising(tmp_path) -> None:
    assert not _da_bi_thay(_fact_path(tmp_path, 'khong-ton-tai'))


# Removing index lines.


def test_removes_line_of_superseded_fact(tmp_path) -> None:
    curator = _feature(tmp_path)
    _old_and_new_price(tmp_path)
    index = _index(
        tmp_path,
        '- [Giá cũ](facts/gia-cu.md) - bảng giá 2025',
        '- [Giá mới](facts/gia-moi.md) - bảng giá 2026',
    )
    outcome = curator._curator_retire_memory(index)
    remaining = _text(index)
    assert outcome['n'] == 1
    assert 'gia-cu.md' not in remaining
    assert 'gia-moi.md' in remaining


def test_never_deletes_the_fact_file(tmp_path) -> None:
    """Only the index line goes; the file stays readable and git can still undo it."""
    curator = _feature(tmp_path)
    _fact(tmp_path, 'gia-cu', superseded_by='gia-moi')
    index = _index(tmp_path, '- [Giá cũ](facts/gia-cu.md) - bảng giá 2025')
    curator._curator_retire_memory(index)
    assert _fact_path(tmp_path, 'gia-cu').is_file()


def test_removes_line_pointing_at_deleted_file(tmp_path) -> None:
    curator = _feature(tmp_path)
    index = _index(tmp_path, '- [Đã xoá tay](facts/khong-con.md) - gì đó')
    outcome = curator._curator_retire_memory(index)
    assert outcome['n'] == 1
    assert 'khong-con.md' not in _text(index)


def test_does_not_remove_by_age(tmp_path) -> None:
    """An old fact that is still true stays. No signal is not proof of no use."""
    curator = _feature(tmp_path)
    _fact(tmp_path, 'nghe-nghiep')
    index = _index(tmp_path, '- [Nghề](facts/nghe-nghiep.md) - làm nước mắm truyền thống')
    assert curator._curator_retire_memory(index) is None
    assert 'nghe-nghiep.md' in _text(index)


def test_keeps_lines_that_are_not_index_entries(tmp_path) -> None:
    curator = _feature(tmp_path)
    _fact(tmp_path, 'a', superseded_by='b')
    _fact(tmp_path, 'b')
    index = _index(
        tmp_path,
        '## Nhóm kinh doanh',
        '- [A](facts/a.md) - cũ',
        '- [B](facts/b.md) - mới',
        '_ghi chú chủ viết tay_',
    )
    curator._curator_retire_memory(index)
    remaining = _text(index)
    assert '## Nhóm kinh doanh' in remaining
    assert '_ghi chú chủ viết tay_' in remaining


def test_normalises_old_em_dash(tmp_path) -> None:
    """MEMORY.md is loaded before every question, so a long dash here reaches both the
    context and the voice. Rule 8 of CLAUDE.md bans it outright, yet older versions
    wrote exactly that character."""
    curator = _feature(tmp_path)
    _fact(tmp_path, 'nghe')
    index = _index(tmp_path, '- [Nghề](facts/nghe.md) \u2014 làm nước mắm')
    curator._curator_retire_memory(index)
    remaining = _text(index)
    assert '\u2014' not in remaining
    assert '- [Nghề](facts/nghe.md) - làm nước mắm' in remaining


# Reindexing must not bring back what was just removed.


def test_reindex_does_not_restore_superseded_fact(tmp_path) -> None:
    """Without this guard two curator passes would fight forever: one removes, one adds."""
    curator = _feature(tmp_path)
    _old_and_new_price(tmp_path)
    index = _index(tmp_path, '- [Giá mới](facts/gia-moi.md) - bảng giá 2026')
    curator._curator_reindex_memory('brain', str(tmp_path))
    remaining = _text(index)
    assert 'gia-cu.md' not in remaining
    assert 'gia-moi.md' in remaining


def test_reindex_still_adds_missing_normal_fact(tmp_path) -> None:
    curator = _feature(tmp_path)
    _fact(tmp_path, 'khach-lon')
    index = _index(tmp_path, '_(Chưa có ký ức nào)_')
    curator._curator_reindex_memory('brain', str(tmp_path))
    assert 'khach-lon.md' in _text(index)


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
