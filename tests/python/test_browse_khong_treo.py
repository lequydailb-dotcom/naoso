"""Guards for /browse: listing folders must never freeze the event loop.

What happened in production: the whole site on the VPS answered 404. The `naota` container still
read "Up", but Docker had marked it unhealthy and Traefik had dropped its route. In the log the
healthcheck got 200 every 30 seconds, then nothing at all after `GET /browse?path=/home`. The app
was alive but HUNG.

Why: `browse` is an `async def` that walked the disk synchronously. The call
`glob.glob(f"{full}/**/*.md", recursive=True)[:500]` reads like a 500 cap, yet the slice only trims
the RESULT after glob has walked the entire tree. /home on the VPS holds the brains plus other
projects, so browsing one folder pinned the event loop and the healthcheck starved.

So two things are checked: the count has a REAL cap (it quits partway), and the scanning happens
off the event loop."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import inspect
import time

import main


def make_tree(base, branches: int, per_branch: int):
    """Deep enough that the old glob-then-slice approach had to walk every file before answering."""
    for b in range(branches):
        leaf = base.joinpath(f'nhanh{b}', *[f'muc{level}' for level in range(6)])
        leaf.mkdir(parents=True)
        for n in range(per_branch):
            (leaf / f'note{n}.md').write_text('x', encoding='utf-8')


def touch(path):
    path.write_text('x', encoding='utf-8')


def run(coro):
    return asyncio.run(coro)


def test_md_count_cap_really_stops_midway(tmp_path):
    # Hitting the cap has to END the walk, not keep going through the remaining branches.
    make_tree(tmp_path, branches=4, per_branch=200)
    got = main._count_md(str(tmp_path), cap=50)
    assert got == 50, f'phải dừng đúng ở trần, nhận {got}'


def test_md_count_exact_under_cap(tmp_path):
    sub = tmp_path / 'con'
    sub.mkdir()
    for f in (tmp_path / 'a.md', sub / 'b.md', sub / 'bo-qua.txt'):
        touch(f)
    assert main._count_md(str(tmp_path), cap=500) == 2


def test_md_count_ignores_symlink_loops(tmp_path):
    # A link back up to an ancestor sends a recursive glob round forever, so links are not followed.
    sub = tmp_path / 'con'
    sub.mkdir()
    touch(sub / 'a.md')
    try:
        (sub / 'vong').symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        return
    t0 = time.time()
    assert main._count_md(str(tmp_path), cap=500) == 1
    assert time.time() - t0 < 5, 'đi theo symlink vòng nên treo'


def test_md_count_skips_unreadable_dirs(tmp_path):
    # A folder that cannot be opened must not break the count.
    touch(tmp_path / 'a.md')
    missing = tmp_path / 'khong-ton-tai'
    assert main._count_md(str(missing), cap=500) == 0


def test_browse_never_scans_disk_on_event_loop(monkeypatch):
    # The incident guard: whatever touches the disk runs OFF the event loop. A ticker counts while
    # a slow scan is in progress; a truly blocked loop ticks 0 times. More than 2 is already a clear
    # split. Asking for more than 5 would only test machine speed (a 0.01s tick on a loaded CI
    # stretches to tens of ms) and turn red for nothing.
    def slow_but_must_not_block(path, dem_md=True):
        time.sleep(0.3)
        return {'path': path, 'parent': None, 'dirs': []}

    monkeypatch.setattr(main, '_browse_sync', slow_but_must_not_block)

    async def ticks_during_browse():
        ticks = [0]

        async def ticker():
            while True:
                ticks[0] += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0.02)
        start = ticks[0]
        await main.browse(path='/bat-ky')
        end = ticks[0]
        task.cancel()
        return end - start

    assert run(ticks_during_browse()) > 2, 'event loop bị khoá suốt lúc quét thư mục'


def test_browse_huge_tree_still_returns_fast(tmp_path):
    make_tree(tmp_path, branches=6, per_branch=400)
    t0 = time.time()
    listing = run(main.browse(path=str(tmp_path)))
    took = time.time() - t0
    dirs = listing['dirs']
    assert len(dirs) == 6
    assert max(d['md'] for d in dirs) <= main._BROWSE_MD_CAP
    # 2400 files: with the cap the answer is near instant, the old glob-everything-then-slice was an
    # order of magnitude slower. 8 seconds tells them apart whatever the disk speed.
    assert took < 8, f'quét mất {took:.1f}s - trần không có tác dụng'


def test_md_count_stops_on_deadline(tmp_path):
    # A file cap alone is not enough: a vast tree with hardly any .md (think C:\Windows) never
    # reaches it. Once the deadline passes the count stops, even at zero.
    make_tree(tmp_path, branches=4, per_branch=50)
    root = str(tmp_path)
    assert main._count_md(root, cap=500, deadline=time.monotonic() - 1) == 0
    assert main._count_md(root, cap=500, deadline=time.monotonic() + 60) == 200


def test_browse_slow_disk_returns_within_total_cap(tmp_path, monkeypatch):
    # Seen for real: picking drive C froze the picker on "Loading..." because every folder had its
    # .md counted. Folders past the time budget just come back without a number.
    for n in range(20):
        (tmp_path / f'thu-muc-{n:02d}').mkdir()

    def count_until_deadline(root, cap, deadline=None):
        assert deadline is not None, '_browse_sync gọi đếm mà không truyền deadline'
        time.sleep(max(0.0, deadline - time.monotonic()))
        return 1

    monkeypatch.setattr(main, '_count_md', count_until_deadline)
    budgets = {
        '_BROWSE_DIR_BUDGET_S': 0.05,
        '_BROWSE_HERE_BUDGET_S': 0.05,
        '_BROWSE_TOTAL_BUDGET_S': 0.3,
    }
    for name, seconds in budgets.items():
        monkeypatch.setattr(main, name, seconds)
    t0 = time.monotonic()
    dirs = main._browse_sync(str(tmp_path), True)['dirs']
    took = time.monotonic() - t0
    assert len(dirs) == 20, 'hết giờ đếm không được làm mất thư mục nào'
    counted = sum(1 for d in dirs if d['md'] is not None)
    assert 0 < counted < 20, 'phải đếm vài thư mục đầu rồi bỏ nhãn phần còn lại'
    assert took < 1.5, f'duyệt mất {took:.2f}s, trần tổng không có tác dụng'


def test_browse_still_returns_right_data(tmp_path):
    brain = tmp_path / 'brain-a'
    brain.mkdir()
    touch(brain / 'note.md')
    (tmp_path / '.an').mkdir()
    listing = run(main.browse(path=str(tmp_path)))
    names = [d['name'] for d in listing['dirs']]
    assert names == ['brain-a'], 'thư mục ẩn phải bị lọc'
    assert listing['dirs'][0]['md'] == 1
    assert listing['path'] == str(tmp_path)


def test_browse_md0_skips_count_and_flags_git_repo(tmp_path):
    # The Coding page asks with md=0: no .md counting, but a git flag per folder. Counting inside
    # every sub-folder is precisely the kind of scan that once hung the server.
    project = tmp_path / 'du-an'
    (project / '.git').mkdir(parents=True)
    touch(project / 'ghi-chu.md')
    (tmp_path / 'thu-muc-thuong').mkdir()

    listing = run(main.browse(path=str(tmp_path), md=0))
    found = {d['name']: d for d in listing['dirs']}
    assert sorted(found) == ['du-an', 'thu-muc-thuong']
    assert found['du-an']['md'] is None, 'md=0 mà vẫn đếm'
    assert listing['here_md'] is None
    assert found['du-an']['git'] is True
    assert found['thu-muc-thuong']['git'] is False


def test_browse_md0_never_calls_counter(tmp_path, monkeypatch):
    # The strict form: not "count and discard" but no counting whatsoever.
    (tmp_path / 'con').mkdir()

    def forbidden(*args, **kwargs):
        raise AssertionError('md=0 mà vẫn gọi _count_md')

    monkeypatch.setattr(main, '_count_md', forbidden)
    listing = run(main.browse(path=str(tmp_path), md=0))
    assert [d['name'] for d in listing['dirs']] == ['con']


def test_browse_default_still_counts_md(tmp_path):
    # The brain picker still needs the .md number: the new md=0 path must leave the old one intact.
    brain = tmp_path / 'brain-a'
    brain.mkdir()
    touch(brain / 'note.md')
    listing = run(main.browse(path=str(tmp_path)))
    assert listing['dirs'][0]['md'] == 1
    assert listing['here_md'] == 1


def test_is_repo_recognises_linked_worktree(tmp_path):
    # Inside a linked worktree `.git` is a FILE pointing elsewhere, not a folder.
    worktree = tmp_path / 'wt'
    worktree.mkdir()
    (worktree / '.git').write_text('gitdir: /x/.git/worktrees/wt\n', encoding='utf-8')
    plain = tmp_path / 'tron'
    plain.mkdir()
    assert main._la_repo(str(worktree)) is True
    assert main._la_repo(str(plain)) is False


def test_browse_short_error_on_bad_path():
    listing = run(main.browse(path='/duong-dan-khong-ton-tai-abc'))
    assert 'error' in listing
    assert listing['dirs'] == []


def test_browse_is_still_async():
    assert inspect.iscoroutinefunction(main.browse)


# CI starts every file as a plain script, not via pytest. Without this block the module would only
# define functions and exit 0 having asserted nothing; seven files once sat like that, hiding four
# RED assertions (see CHANGELOG).
if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
