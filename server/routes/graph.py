"""Note graph routes: the `GET /graph` snapshot, its counts and the live `WS /ws/graph` feed.

Moved out of main.py; the brain and vault folders arrive through `deps` (see register) rather
than main's globals. Two details look removable and are not:

- `ws_graph` checks the login itself before accepting. main's `_auth_guard` middleware only
  sees HTTP requests, never a websocket scope, so without that check the socket is open to all.
- watchfiles is imported inside the functions that use it: when the library is missing the
  feed falls back to the sparse rescan instead of the whole app failing at startup."""

import asyncio
import contextlib
import dataclasses
import importlib
import json
import os
import pathlib
import sys
import threading
import time
from typing import Callable, Iterable, Optional

import fastapi

import config
import graph_builder
from graph_builder import doc_wikilink


@dataclasses.dataclass
class GraphDeps:
    """All this module needs from main: the default brain folder and the vault path."""

    default_brain_dir: Callable[[], pathlib.Path]
    vault_path: Callable[[], str]


# What register() was given; read on every request, so main may pass late-bound callables.
_wired: dict = {'deps': None}


def _brain_root() -> str:
    return str(_wired['deps'].default_brain_dir())


def _vault_root() -> str:
    return _wired['deps'].vault_path()


def _resolve_graph_roots(source: str, path: Optional[str] = None) -> list:
    """The folders to scan for a source choice (all | brain | vault), or the explicit `path`."""
    if path:
        return [path]
    match source:
        case 'brain':
            return [_brain_root()]
        case 'vault':
            return [_vault_root()]
    return [_brain_root(), _vault_root()]


def _quiet(errors, action: Callable, *args, default=None):
    """`action(*args)`, or `default` when it raises one of `errors`."""
    try:
        return action(*args)
    except errors:
        return default


# ---- Live graph: new or changed .md notes are pushed to the screen as they appear ----


def _md_mtimes_in(folder: str, found: dict) -> None:
    """Record the mtime of every .md file directly inside `folder`; unreadable entries are skipped."""
    with contextlib.suppress(OSError), os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.endswith('.md') and entry.is_file():
                with contextlib.suppress(OSError):
                    found[entry.path] = entry.stat().st_mtime


def _scan_md_mtimes(roots: Iterable) -> dict:
    """{full path: mtime} of the .md notes under the roots, hidden folders (.git, .obsidian...) skipped.

    Hidden folders are pruned while walking rather than filtered afterwards (the old glob went into
    .git/.obsidian first, which was most of the scan time on a big vault), and the mtime comes from
    os.scandir, whose DirEntry.stat is already filled in on Windows."""
    found: dict = {}
    for base in roots:
        if not base or not os.path.isdir(base):
            continue
        for folder, subfolders, _names in os.walk(base):
            subfolders[:] = [name for name in subfolders if name[:1] != '.']
            _md_mtimes_in(folder, found)
    return found


def _root_of(fpath, roots: list) -> str:
    note = pathlib.Path(fpath)
    holder = next((candidate for candidate in roots if note.is_relative_to(candidate)), None)
    if holder is not None:
        return holder
    return roots[0] if roots else os.path.dirname(fpath)


def _born_at(fpath) -> float:
    """When the note came to be: the earlier of its birth (or ctime) and its mtime, 0 if unreadable."""
    info = _quiet(OSError, os.stat, fpath)
    if info is None:
        return 0
    return min(getattr(info, 'st_birthtime', info.st_ctime), info.st_mtime)


def _link_targets(fpath, own_id: str) -> list:
    """Wikilink targets (lowercase stems) of a note, without itself, first occurrence order kept."""
    found: list = []
    with contextlib.suppress(Exception):
        content = pathlib.Path(fpath).read_text(encoding='utf-8', errors='replace')
        for t in doc_wikilink(content):
            if t != own_id:
                found.append(t)
    return list(dict.fromkeys(found))


def _node_payload(fpath, roots: list) -> tuple:
    """The node dict for one file, shaped like build_graph's, plus its wikilink targets."""
    note = pathlib.Path(fpath)
    base = _root_of(fpath, roots)
    relative = note.relative_to(base).as_posix() if note.is_relative_to(base) else note.name
    node = dict(
        id=note.stem.lower(),
        label=note.stem,
        folder=graph_builder._top_folder(relative),
        color=graph_builder._color_for(relative),
        path=f'{pathlib.Path(base).name}/{relative}',
        links=0,
        # birth time, so a live node also lands in the right place in the timelapse
        t=_born_at(fpath),
    )
    return node, _link_targets(fpath, node['id'])


# Seconds between full rescans: the safety net for network drives (NFS/SMB) that send no file events.
_GRAPH_SPARSE_RESCAN = 300


def _hidden_in_roots(fpath, roots: Iterable) -> bool:
    """True when the file sits in a hidden folder (.git, .obsidian, .trash...) of the root holding it."""
    for base in roots:
        # relpath raises ValueError across Windows drives: that root cannot hold the file
        relative = _quiet(ValueError, os.path.relpath, fpath, base)
        if relative is not None and not relative.startswith('..'):
            return any(part[:1] == '.' for part in relative.split(os.sep))
    return False


# ---- One OS file watcher per folder, shared by every graph socket ----
# watchfiles builds its RustNotify (one inotify watch per folder) while HOLDING the GIL, so a
# thread of its own did not free the event loop: a 60 000-folder tree froze the loop 0.54 s of a
# 0.60 s build in a test, and after that release the owner's /health/loop still listed graph.py
# _fs_watcher 4 times, up to 2.74 s, the latest right after a phone reconnected. Each graph tab and
# each reconnect used to build its own watcher. Now the first socket builds the watcher of a
# folder, later sockets join it, and it outlives the last one for a while, so a reload, a second
# tab or a phone waking up costs nothing.
_WATCH_LINGER_S = 900  # how long a watcher outlives its last graph socket, in seconds


@dataclasses.dataclass(eq=False)
class _SharedWatch:
    root: str
    # (event loop, asyncio.Queue) of every graph socket listening
    subscribers: set = dataclasses.field(default_factory=set)
    stop: threading.Event = dataclasses.field(default_factory=threading.Event)
    # monotonic time the last socket left; None while someone listens
    idle_since: Optional[float] = None


# root -> _SharedWatch, holding only watchers whose thread is starting or running
_shared_watches: dict = {}
_shared_lock = threading.Lock()


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _watch_roots(roots: Iterable) -> list:
    """Existing roots, normalised, minus any root inside another one (it would be watched twice)."""
    existing = {os.path.normpath(os.path.abspath(r)) for r in roots if r and os.path.isdir(r)}
    kept: list = []
    for folder in sorted(existing):
        if all(not _inside(folder, outer) for outer in kept):
            kept.append(folder)
    return kept


def _registered(watch: _SharedWatch) -> bool:
    """Is `watch` still the live watcher of its folder? Call with _shared_lock held."""
    return _shared_watches.get(watch.root) is watch


def _hand_out(watch: _SharedWatch, paths) -> None:
    """Give one batch of changed notes to every socket listening on `watch`."""
    with _shared_lock:
        listeners = list(watch.subscribers)
    for loop, inbox in listeners:
        # RuntimeError: that loop is closing, so nobody listens there any more
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(inbox.put_nowait, paths)


def _watch_run(watch: _SharedWatch) -> None:
    """Thread body: watch one folder and hand each batch of changed notes to its sockets."""
    try:
        import watchfiles

        wanted = (watchfiles.Change.added, watchfiles.Change.modified)
        batches = watchfiles.watch(
            watch.root,
            stop_event=watch.stop,
            raise_interrupt=False,
            watch_filter=lambda _change, path: path.endswith('.md'),
        )
        for changes in batches:
            paths = frozenset(path for change, path in changes if change in wanted)
            if paths:
                _hand_out(watch, paths)
    except Exception as problem:
        print(f'[ws_graph watcher] {type(problem).__name__}: {problem}', file=sys.stderr)
    finally:
        with _shared_lock:
            if _registered(watch):
                _shared_watches.pop(watch.root)


def _watch_join(roots: Iterable, loop, queue: asyncio.Queue) -> list:
    """Join the shared watcher of each root, starting those not running yet; returns the ones joined."""
    try:
        importlib.import_module('watchfiles')
    except ImportError:  # no watchfiles here: only the sparse rescan is left, which still works
        print('[ws_graph] thiếu watchfiles - node mọc theo nhịp quét thưa', file=sys.stderr)
        return []
    watchers: list = []
    for folder in _watch_roots(roots):
        with _shared_lock:
            existing = _shared_watches.get(folder)
            watch = existing or _SharedWatch(folder)
            _shared_watches[folder] = watch
            watch.subscribers.add((loop, queue))
            watch.idle_since = None
        if existing is None:
            runner = threading.Thread(
                target=_watch_run, args=(watch,), name='ws-graph-watch', daemon=True
            )
            runner.start()
        watchers.append(watch)
    return watchers


def _watch_leave(watchers: Iterable, loop, queue: asyncio.Queue) -> None:
    """Leave the joined watchers; one left alone stops after _WATCH_LINGER_S unless a socket rejoins."""
    for watch in watchers:
        with _shared_lock:
            watch.subscribers.discard((loop, queue))
            alone = not watch.subscribers and _registered(watch)
            if alone:
                watch.idle_since = time.monotonic()
        if alone:
            loop.call_later(_WATCH_LINGER_S, _watch_reap, watch)


def _watch_reap(watch: _SharedWatch) -> None:
    with _shared_lock:
        idle = not watch.subscribers and watch.idle_since is not None and _registered(watch)
        # a later leave restarted the clock and scheduled its own reap
        if not idle or time.monotonic() - watch.idle_since < _WATCH_LINGER_S - 0.5:
            return
        _shared_watches.pop(watch.root)
    watch.stop.set()


def _newer(mtime: float, before) -> Optional[bool]:
    """True for a note never seen, False for one changed since, None when nothing moved."""
    if before is None:
        return True
    return False if mtime > before + 0.001 else None


async def _graph_feed(socket: fastapi.WebSocket) -> None:
    """The live feed behind /ws/graph, once the socket has been accepted."""
    params = socket.query_params
    roots = _resolve_graph_roots(params.get('source', 'all'), params.get('path') or None)
    # baseline taken at connect time, so only notes born or changed afterwards are reported
    known = await asyncio.to_thread(_scan_md_mtimes, roots)
    queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    # Each folder's OS watch is shared with the other graph sockets (see _SharedWatch): only the
    # first socket after a quiet spell pays for building it.
    watchers = _watch_join(roots, loop, queue)

    async def rescan_now_and_then():
        while await asyncio.sleep(_GRAPH_SPARSE_RESCAN, True):
            await queue.put(None)  # None asks for a full rescan

    sparse = asyncio.create_task(rescan_now_and_then())
    # The client never sends anything on this socket: this receive lives only to notice the
    # disconnect (the old poll found it through a failing periodic send; the feed is now quiet).
    hangup = asyncio.create_task(socket.receive())
    pending_batch = asyncio.create_task(queue.get())
    try:
        while True:
            finished, _rest = await asyncio.wait(
                {hangup, pending_batch}, return_when=asyncio.FIRST_COMPLETED
            )
            if hangup in finished:
                # collect its exception, if any, so no warning is printed
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    hangup.result()
                break
            batch = pending_batch.result()
            pending_batch = asyncio.create_task(queue.get())
            changed: list = []
            if batch is None:
                # sparse rescan: diff everything, as the old poll did
                fresh = await asyncio.to_thread(_scan_md_mtimes, roots)
                for note, mtime in fresh.items():
                    born = _newer(mtime, known.get(note))
                    if born is not None:
                        changed.append((note, born))
                known = fresh
            else:
                # OS events: touch exactly the files reported
                for note in batch:
                    visible = not _hidden_in_roots(note, roots)
                    # None: removed or renamed meanwhile
                    mtime = _quiet(OSError, os.path.getmtime, note) if visible else None
                    if mtime is None:
                        continue
                    born = _newer(mtime, known.get(note))
                    if born is not None:
                        changed.append((note, born))
                    known[note] = mtime
            for note, born in changed[:80]:  # a burst is capped
                node, targets = await asyncio.to_thread(_node_payload, note, roots)
                message = {'type': 'graph_add', 'node': node, 'linkTargets': targets, 'isNew': born}
                await socket.send_text(json.dumps(message, ensure_ascii=False))
    except (fastapi.WebSocketDisconnect, asyncio.CancelledError):
        # TestClient (and some proxies) cancel the task right after sending the disconnect.
        # CancelledError is not an Exception; letting it out would make closing the socket raise
        # even though every graph_add before it went out fine.
        pass
    except Exception as problem:
        print(f'[ws_graph] {type(problem).__name__}: {problem}', file=sys.stderr)
    finally:
        # Leave the shared watchers first, so nothing reaches this socket's queue any more. The
        # watcher keeps running for the next graph socket and stops through its stop_event after
        # _WATCH_LINGER_S, so a reload (F5) no longer builds a new one. On macOS every new watcher
        # used to leave an FSEvents Unix socket behind when it was only cancelled, until
        # ``maxfiles=256`` turned every API call into ``OSError: [Errno 24] Too many open files``;
        # one long-lived watcher per folder, stopped by its event, cannot pile up like that.
        _watch_leave(watchers, loop, queue)
        helpers = (sparse, hangup, pending_batch)
        for task in helpers:
            if not task.done():
                task.cancel()
        # A proxy or TestClient may cancel right after the disconnect; a normal close of the
        # socket must not turn into an error because of it.
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*helpers, return_exceptions=True)


def _make_router() -> fastapi.APIRouter:
    routes = fastapi.APIRouter()
    query = fastapi.Query

    @routes.get('/graph')
    async def graph(
        request: fastapi.Request,
        source: str = query('all', description='all | brain | vault'),
        path: str = query(None, description='Đường dẫn folder tùy ý (ưu tiên nếu có)'),
        orphans: int = query(
            0, description='1 = hiện cả note cô đơn (0 kết nối), như graph view Obsidian'
        ),
    ):
        """The Graphify layer: the note connection graph built from wikilinks.

        Building it touches the disk (a scan plus reading changed files), so it runs on a worker
        thread; done on the event loop it would stall the whole server while every other request
        queues. The reply carries an ETag from the vault signature: the browser asks again with
        If-None-Match (`Cache-Control: no-cache`) and gets an empty 304 when no note changed, so
        going back to a brain just viewed does not download the whole graph again. The JSON is
        compact and gzipped by the `nen_phan_hoi` middleware."""
        roots = _resolve_graph_roots(source, path)
        signature, data = await asyncio.to_thread(
            graph_builder.graph_with_etag, roots, include_orphans=bool(orphans)
        )
        quoted = f'"g-{signature}"'
        headers = {'ETag': quoted, 'Cache-Control': 'no-cache'}
        if quoted in (request.headers.get('if-none-match') or ''):
            return fastapi.Response(status_code=304, headers=headers)
        # also on a worker thread: a 2000-note brain's graph is about 1 MB of JSON
        body = await asyncio.to_thread(json.dumps, data, ensure_ascii=False, separators=(',', ':'))
        return fastapi.Response(body, media_type='application/json', headers=headers)

    @routes.get('/graph/counts')
    async def graph_counts(
        source: str = query('brain', description='all | brain | vault'),
        path: str = query(None, description="A brain folder (the picker's path:<folder> value)"),
    ):
        """Note and link counts of one brain as its graph shows them, for the brain picker.

        Asked only when the picker opens, never at page load, and counted on a worker thread
        from the per-file link cache."""
        roots = _resolve_graph_roots(source, path)
        return await asyncio.to_thread(graph_builder.graph_counts, roots)

    @routes.websocket('/ws/graph')
    async def ws_graph(socket: fastapi.WebSocket) -> None:
        """Push notes live as .md files are born or change.

        File EVENTS from the OS arrive through watchfiles (inotify on Linux, FSEvents on macOS,
        ReadDirectoryChangesW on Windows, shipped with uvicorn[standard]) instead of a 4 s poll:
        an unchanged vault stays fully quiet and a node appears AS SOON AS its file is written.
        The old poll ran an endless full-vault scan per tab that 99% of the time found nothing.
        Safety net: a sparse rescan every _GRAPH_SPARSE_RESCAN seconds in to_thread catches
        what events miss (vaults on network drives, events dropped in a huge burst)."""
        session = socket.cookies.get('naota_session', '')
        if config.gate_active() and not config.valid_session(session):
            await socket.close(1008)
        else:
            await socket.accept()
            await _graph_feed(socket)

    return routes


def register(app, deps: GraphDeps) -> fastapi.APIRouter:
    """Attach the router to the app, called at EXACTLY the old spot in main.py (see routes/__init__.py)."""
    _wired['deps'] = deps
    routes = _make_router()
    app.include_router(routes)
    return routes
