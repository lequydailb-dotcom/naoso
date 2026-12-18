"""The /browse endpoint must not block the event loop.

THE REAL INCIDENT: the VPS answered 404 for the whole site. The `naota` container was still "Up"
but Docker labelled it unhealthy, so Traefik removed the route. The log showed the healthcheck
returning 200 every 30 seconds and then going SILENT right after the line `GET /browse?path=/home`:
the app had not died, it had HUNG.

The cause: `browse` is declared `async def` but scanned the disk synchronously inside. The line
`glob.glob(f"{full}/**/*.md", recursive=True)[:500]` looks capped at 500, but the slice applies only
to the RESULT, and glob had already walked the whole directory tree. On the VPS, /home holds the
brains and other projects' data, so one request that browsed a folder froze the event loop hard and
starved the healthcheck.

Two conditions must hold: the count has a REAL cap (it stops midway), and the scan runs off the
event loop."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import inspect
import time

import main


# A tree big enough that the old scanning method had to walk all of it before it could answer.
def _deep_tree(root, nhanh: int, moi_nhanh: int):
    for idx in range(nhanh):
        entry = root / f'nhanh{idx}'
        for j in range(6):
            entry = entry / f'muc{j}'
        entry.mkdir(parents=True)
        for k in range(moi_nhanh):
            (entry / f'note{k}.md').write_text('x', encoding='utf-8')


# Reaching the cap means STOP, not walking on through the rest of the tree.
def test_md_count_cap_really_stops_midway(tmp_path):
    _deep_tree(tmp_path, nhanh=4, moi_nhanh=200)
    count = main._count_md(str(tmp_path), cap=50)
    assert count == 50, f'phải dừng đúng ở trần, nhận {count}'


def test_md_count_exact_under_cap(tmp_path):
    (tmp_path / 'a.md').write_text('x', encoding='utf-8')
    (tmp_path / 'con').mkdir()
    (tmp_path / 'con' / 'b.md').write_text('x', encoding='utf-8')
    (tmp_path / 'con' / 'bo-qua.txt').write_text('x', encoding='utf-8')
    assert main._count_md(str(tmp_path), cap=500) == 2


# A symlink pointing back up to its parent makes a recursive glob loop forever, so symlinks are skipped.
def test_md_count_ignores_symlink_loops(tmp_path):
    child_dir = tmp_path / 'con'
    child_dir.mkdir()
    (child_dir / 'a.md').write_text('x', encoding='utf-8')
    try:
        (child_dir / 'vong').symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        return
    xong = time.time()
    count = main._count_md(str(tmp_path), cap=500)
    assert count == 1
    assert time.time() - xong < 5, 'đi theo symlink vòng nên treo'


# A directory without permission must not break the whole count.
def test_md_count_skips_unreadable_dirs(tmp_path):
    (tmp_path / 'a.md').write_text('x', encoding='utf-8')
    assert main._count_md(str(tmp_path / 'khong-ton-tai'), cap=500) == 0


# The incident's guard: the part that touches the disk must run OUTSIDE the event loop. Counting
# heartbeats while a slow scan runs shows it: a really blocked loop counts 0. Requiring more than 2
# already separates the two cases; requiring more than 5 would only add a condition on machine speed
# (a 0.01s beat on a heavily loaded CI drifts to tens of ms), a spurious red for no gain.
def test_browse_never_scans_disk_on_event_loop(monkeypatch):
    def cham_nhung_khong_duoc_khoa(path, dem_md=True):
        time.sleep(0.3)
        return {'path': path, 'parent': None, 'dirs': []}

    monkeypatch.setattr(main, '_browse_sync', cham_nhung_khong_duoc_khoa)

    async def scenario():
        beats = 0

        async def beat():
            nonlocal beats
            while True:
                beats += 1
                await asyncio.sleep(0.01)

        heartbeat_task = asyncio.create_task(beat())
        await asyncio.sleep(0.02)
        beats_before = beats
        await main.browse(path='/bat-ky')
        beats_after = beats
        heartbeat_task.cancel()
        return beats_after - beats_before

    assert asyncio.run(scenario()) > 2, 'event loop bị khoá suốt lúc quét thư mục'


def test_browse_huge_tree_still_returns_fast(tmp_path):
    _deep_tree(tmp_path, nhanh=6, moi_nhanh=400)
    started = time.time()
    result = asyncio.run(main.browse(path=str(tmp_path)))
    elapsed = time.time() - started
    assert len(result['dirs']) == 6
    assert all(entry['md'] <= main._BROWSE_MD_CAP for entry in result['dirs'])

    # 2400 files: the capped version answers almost at once, while the old one (glob the whole tree, then
    # cut) walks everything and is a whole order of magnitude slower. 8s still separates the two without
    # depending on how fast the disk is.
    assert elapsed < 8, f'quét mất {elapsed:.1f}s - trần không có tác dụng'


# A file-count cap is not enough: a huge tree with almost no .md files (like C:\Windows) never
# reaches that cap. Past the deadline the count must stop, even if nothing was counted yet.
def test_md_count_stops_on_deadline(tmp_path):
    _deep_tree(tmp_path, nhanh=4, moi_nhanh=50)
    assert main._count_md(str(tmp_path), cap=500, deadline=time.monotonic() - 1) == 0
    assert main._count_md(str(tmp_path), cap=500, deadline=time.monotonic() + 60) == 200


# Real case: choosing the C drive left the picker hanging on "Loading..." because .md files were
# counted in every folder; folders that run out of time simply lose their number label.
def test_browse_slow_disk_returns_within_total_cap(tmp_path, monkeypatch):
    for idx in range(20):
        (tmp_path / f'thu-muc-{idx:02d}').mkdir()

    def dem_toi_het_gio(root, cap, deadline=None):
        assert deadline is not None, '_browse_sync gọi đếm mà không truyền deadline'
        time.sleep(max(0.0, deadline - time.monotonic()))
        return 1

    monkeypatch.setattr(main, '_count_md', dem_toi_het_gio)
    monkeypatch.setattr(main, '_BROWSE_DIR_BUDGET_S', 0.05)
    monkeypatch.setattr(main, '_BROWSE_HERE_BUDGET_S', 0.05)
    monkeypatch.setattr(main, '_BROWSE_TOTAL_BUDGET_S', 0.3)
    started = time.monotonic()
    result = main._browse_sync(str(tmp_path), True)
    elapsed = time.monotonic() - started
    assert len(result['dirs']) == 20, 'hết giờ đếm không được làm mất thư mục nào'
    with_md = [entry for entry in result['dirs'] if entry['md'] is not None]
    assert 0 < len(with_md) < 20, 'phải đếm vài thư mục đầu rồi bỏ nhãn phần còn lại'
    assert elapsed < 1.5, f'duyệt mất {elapsed:.2f}s, trần tổng không có tác dụng'


def test_browse_still_returns_right_data(tmp_path):
    (tmp_path / 'brain-a').mkdir()
    (tmp_path / 'brain-a' / 'note.md').write_text('x', encoding='utf-8')
    (tmp_path / '.an').mkdir()
    result = asyncio.run(main.browse(path=str(tmp_path)))
    ten = [entry['name'] for entry in result['dirs']]
    assert ten == ['brain-a'], 'thư mục ẩn phải bị lọc'
    assert result['dirs'][0]['md'] == 1
    assert result['path'] == str(tmp_path)


# The path for the Coding page: md=0 skips the .md counting entirely and reports a git flag. Counting
# per sub-folder is exactly the scan style that once hung the server.
def test_browse_md0_skips_count_and_flags_git_repo(tmp_path):
    (tmp_path / 'du-an').mkdir()
    (tmp_path / 'du-an' / '.git').mkdir()
    (tmp_path / 'du-an' / 'ghi-chu.md').write_text('x', encoding='utf-8')
    (tmp_path / 'thu-muc-thuong').mkdir()

    result = asyncio.run(main.browse(path=str(tmp_path), md=0))
    by_name = {entry['name']: entry for entry in result['dirs']}
    assert set(by_name) == {'du-an', 'thu-muc-thuong'}
    assert by_name['du-an']['md'] is None, 'md=0 mà vẫn đếm'
    assert result['here_md'] is None
    assert by_name['du-an']['git'] is True
    assert by_name['thu-muc-thuong']['git'] is False


# Hard guarantee: not "count, then throw away" but NOT COUNTING at all.
def test_browse_md0_never_calls_counter(tmp_path, monkeypatch):
    (tmp_path / 'con').mkdir()

    def khong_duoc_goi(*a, **k):
        raise AssertionError('md=0 mà vẫn gọi _count_md')

    monkeypatch.setattr(main, '_count_md', khong_duoc_goi)
    result = asyncio.run(main.browse(path=str(tmp_path), md=0))
    assert [entry['name'] for entry in result['dirs']] == ['con']


# The brain picker must still see the .md number: adding a new path must not change the old one.
def test_browse_default_still_counts_md(tmp_path):
    (tmp_path / 'brain-a').mkdir()
    (tmp_path / 'brain-a' / 'note.md').write_text('x', encoding='utf-8')
    result = asyncio.run(main.browse(path=str(tmp_path)))
    assert result['dirs'][0]['md'] == 1
    assert result['here_md'] == 1


# In a secondary worktree `.git` is a FILE, not a folder.
def test_is_repo_recognises_linked_worktree(tmp_path):
    linked_dir = tmp_path / 'wt'
    linked_dir.mkdir()
    (linked_dir / '.git').write_text('gitdir: /x/.git/worktrees/wt\n', encoding='utf-8')
    assert main._la_repo(str(linked_dir)) is True
    loop_dir = tmp_path / 'tron'
    loop_dir.mkdir()
    assert main._la_repo(str(loop_dir)) is False


def test_browse_short_error_on_bad_path():
    result = asyncio.run(main.browse(path='/duong-dan-khong-ton-tai-abc'))
    assert 'error' in result and result['dirs'] == []


def test_browse_is_still_async():
    assert inspect.iscoroutinefunction(main.browse)


# CI runs each file as a script, not through pytest. Without this block the file would define
# functions and exit 0 without running a single assertion. Seven files were once in that state, and
# four assertions inside them were RED with nobody noticing (see CHANGELOG).
if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
