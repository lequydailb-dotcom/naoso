"""Watchdog for the asyncio event loop: names the code that freezes the server.

Background. The dashboard keeps one WebSocket to the server. Heavy synchronous work on the
loop (a big file read, a slow sqlite query, waiting on a subprocess outside a thread) stops the
loop from answering pings or accepting sockets, so every open page on every device says
"Mất kết nối tới máy chủ" until the work finishes. The logs never said which code was to blame.

Mechanism. A small asyncio task writes a timestamp every TICK_S. A daemon thread reads it; once
the loop has missed BLOCK_S it grabs the loop thread's Python stack (sys._current_frames) a
single time per incident, prints it to stderr, and keeps the newest _INCIDENTS_KEPT incidents (with
their final length once the loop recovers) for GET /health/loop. Frames are only read; the loop
is never interrupted.

Crashes. A long "Mất kết nối" can also mean the process died (out of memory, a crash) and came
back. `start(state_dir)` maintains a heartbeat file; when a new boot finds the previous run's
heartbeat without the clean-stop flag, it logs an unexpected restart with the last time the old
process was alive, also shown in GET /health/loop.

Short freezes. BLOCK_S (2 s) is enough to drop sockets but hides lag. The owner noticed "a few
seconds" on page loads and chat switches while the loop stalled 0.3 to 1.5 s at a time (the
Kanban dispatcher writing SQLite on the loop) and none of it showed up here. So any freeze of
SLOW_S or longer is sampled as well: while it lasts, the watch thread reads the loop's stack on
every tick, and the freeze is charged to the Naota code seen most often. GET /health/loop lists
these spots by total time lost (`slow_top`) and by recency (`slow_recent`).
"""

import asyncio
import contextlib
import json
import os
import sys
import threading
import time
import traceback
from collections import deque


def _env_seconds(name: str, fallback: str, floor: float) -> float:
    try:
        return max(floor, float(os.environ.get(name, fallback)))
    except ValueError:
        return float(fallback)


# 50 ms ticks (it used to be 250) so a freeze of a few hundred ms is timed to within one tick.
TICK_S = 0.05
BLOCK_S = _env_seconds('NAOTA_LOOP_BLOCK_S', '2', 0.2)
SLOW_S = _env_seconds('NAOTA_LOOP_SLOW_S', '0.3', 0.1)
_SLOW_LOG_S = 1.0  # a slow spot at least this long also gets one line in the server log
_PLACES_KEPT = 40  # code places remembered; the one with the least time lost is dropped first
_SLOW_SPOTS_KEPT = 30
_INCIDENTS_KEPT = 20
_STACK_DEPTH = 14
_HEARTBEAT_EVERY_S = 10.0
_RESTARTS_KEPT = 10
CLIENT_DROPS = 30
_SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
_NO_FRAME = '(no Python frame: C code or the interpreter)'

_paths = {'beat': None, 'restarts': None}
# The watched loop: its thread, its latest stamp, when watching began.
_watched = {'thread': None, 'tick': 0.0, 'since': 0.0, 'started': False}
# What is open right now: a blocking incident and a slow spot, each None between freezes.
_open = {'incident': None, 'spot': None}
_incidents: deque = deque(maxlen=_INCIDENTS_KEPT)
_slow_by_place: dict = {}
_slow_latest: deque = deque(maxlen=_SLOW_SPOTS_KEPT)
_page_reports: deque = deque(maxlen=CLIENT_DROPS)
_lock = threading.Lock()


def _log(text: str) -> None:
    print(f'[loop] {text}', file=sys.stderr, flush=True)


def _tick(loop) -> None:
    """A timer callback on the watched loop: the stamp only moves while the loop is free to run
    it. It schedules itself again, one callback per tick."""
    _watched['tick'] = time.monotonic()
    loop.call_later(TICK_S, _tick, loop)


def _loop_frames(thread_id):
    """Extracted stack of the given thread, or None when it has no Python frame."""
    top = sys._current_frames().get(thread_id) if thread_id else None
    return None if top is None else traceback.extract_stack(top)


def _tail_lines(frames) -> list:
    # The innermost frames matter: that is where the loop is stuck.
    return [line.rstrip() for line in traceback.format_list(frames[-_STACK_DEPTH:])]


def _stack_of(thread_id) -> list:
    frames = _loop_frames(thread_id)
    return [] if frames is None else _tail_lines(frames)


def _is_naota_frame(frame) -> bool:
    name = frame.filename
    return name.startswith(_SERVER_DIR) and not name.endswith('loop_watch.py')


def _where(thread_id) -> tuple:
    """(place, stack) of the loop thread right now. The place joins the three innermost Naota
    frames, innermost first; without any, the very last frame stands in."""
    frames = _loop_frames(thread_id) or []
    picked = [f for f in frames if _is_naota_frame(f)][-3:] or frames[-1:]
    labels = [f'{os.path.basename(f.filename)}:{f.lineno} {f.name}' for f in picked[::-1]]
    return ' < '.join(labels), (_tail_lines(frames) if frames else [])


def _close_slow_spot(spot: dict) -> None:
    """Charge a finished slow spot to the place most of its samples came from. Hold _lock."""
    counts = spot['samples']
    place = max(counts, key=counts.get) if counts else _NO_FRAME
    seconds = round(spot['seconds'], 2)
    entry = _slow_by_place.setdefault(
        place, {'where': place, 'count': 0, 'total_s': 0.0, 'max_s': 0.0, 'stack': []}
    )
    entry['count'] += 1
    entry['total_s'] = round(entry['total_s'] + seconds, 2)
    if seconds >= entry['max_s']:
        entry['max_s'] = seconds
        entry['stack'] = spot['stacks'].get(place) or entry['stack']
    entry['last_at'] = spot['at']
    if len(_slow_by_place) > _PLACES_KEPT:
        cheapest = min(_slow_by_place, key=lambda key: _slow_by_place[key]['total_s'])
        del _slow_by_place[cheapest]
    _slow_latest.append({'at': spot['at'], 'seconds': seconds, 'where': place})
    # From BLOCK_S up the incident has already printed its stack.
    if _SLOW_LOG_S <= seconds < BLOCK_S:
        _log(f'slow {seconds:.1f}s at {place}')


def _follow_slow_spot(lag: float) -> None:
    """While the loop lags SLOW_S or more, sample its stack each tick; close the spot when the
    loop ticks again."""
    spot = _open['spot']
    still_slow = lag >= SLOW_S
    if still_slow:
        _sample_slow_spot(spot, lag)
    elif spot is not None:
        _open['spot'] = None
        _close_slow_spot(spot)


def _sample_slow_spot(spot, lag: float) -> None:
    if spot is None:
        spot = {'at': time.time() - lag, 'seconds': lag, 'samples': {}, 'stacks': {}}
        _open['spot'] = spot
    spot['seconds'] = max(spot['seconds'], lag)
    place, stack = _where(_watched['thread'])
    # A frame-less sample (C code) is not counted; the spot then falls back to _NO_FRAME.
    if place:
        spot['samples'][place] = spot['samples'].get(place, 0) + 1
        spot['stacks'].setdefault(place, stack)


def _follow_incident(lag: float) -> None:
    """Open, extend or close the current blocking incident. Hold _lock."""
    open_one = _open['incident']
    blocked = lag >= BLOCK_S
    if open_one is None and blocked:
        incident = {
            'at': time.time() - lag,
            'seconds': round(lag, 2),
            'ended': False,
            'stack': _stack_of(_watched['thread']),
        }
        _open['incident'] = incident
        _incidents.append(incident)
        where = '\n'.join(incident['stack'])
        _log(f'the event loop has been blocked {lag:.1f}s, here:\n{where}')
    elif open_one is not None and blocked:
        open_one['seconds'] = round(lag, 2)
    elif open_one is not None:
        open_one['ended'] = True
        _open['incident'] = None
        _log(f'the event loop is free again after ~{open_one["seconds"]:.1f}s')


def _watch_forever() -> None:
    while True:
        time.sleep(TICK_S)
        stamp = _watched['tick']
        if stamp:
            lag = time.monotonic() - stamp
            with _lock:
                _follow_slow_spot(lag)
                _follow_incident(lag)


def _load(path, fallback):
    if not path or not os.path.isfile(path):
        return fallback
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except Exception:  # noqa: BLE001 - a half-written file only costs the diagnostics
        return fallback


def _save(path, data) -> None:
    # Diagnostics are never worth an error, so any failure here is dropped.
    if path:
        with contextlib.suppress(Exception):
            scratch = os.path.splitext(path)[0] + '.tmp'
            with open(scratch, 'w', encoding='utf-8') as handle:
                handle.write(json.dumps(data))
            os.replace(scratch, path)


def _write_heartbeat(clean: bool = False) -> None:
    _save(_paths['beat'], {'pid': os.getpid(), 'alive': time.time(), 'clean': clean})


def _heartbeat(loop) -> None:
    """Write the heartbeat now and again every _HEARTBEAT_EVERY_S. The write runs in a worker
    thread so a slow disk never freezes the loop itself."""
    loop.run_in_executor(None, _write_heartbeat)
    loop.call_later(_HEARTBEAT_EVERY_S, _heartbeat, loop)


def _usable_folder(state_dir):
    """`state_dir` as an existing folder (created when missing), or '' when unusable."""
    folder = os.fspath(state_dir) if state_dir else ''
    with contextlib.suppress(OSError):
        if folder:
            os.makedirs(folder, exist_ok=True)
        return folder
    return ''


def _note_restart(state_dir) -> None:
    """Point the heartbeat at `state_dir`, record a crash of the previous process if its last
    heartbeat lacks the clean flag, then write a fresh heartbeat."""
    folder = _usable_folder(state_dir)
    if folder:
        _check_previous_run(folder)
        _write_heartbeat(clean=False)


def _check_previous_run(folder: str) -> None:
    _paths['beat'] = os.path.join(folder, 'loop_beat.json')
    _paths['restarts'] = os.path.join(folder, 'loop_restarts.json')
    last = _load(_paths['beat'], None)
    crashed = isinstance(last, dict) and not last.get('clean') and last.get('pid') != os.getpid()
    if crashed:
        history = _load(_paths['restarts'], [])
        kept = history[-(_RESTARTS_KEPT - 1) :] if isinstance(history, list) else []
        kept.append(
            {'last_alive': last.get('alive'), 'booted': time.time(), 'pid': last.get('pid')}
        )
        _save(_paths['restarts'], kept)
        _log(f'the previous server process ({last.get("pid")}) stopped without a clean shutdown')


def stop() -> None:
    """Flag a clean shutdown; call it from the shutdown hook."""
    _write_heartbeat(clean=True)


def start(loop: asyncio.AbstractEventLoop | None = None, state_dir: str | None = None) -> bool:
    """Start watching the running loop; call it from the startup hook. A second call does
    nothing and returns False."""
    if _watched['started']:
        return False
    target = loop or asyncio.get_running_loop()
    _note_restart(state_dir)
    if _paths['beat'] is not None:
        _heartbeat(target)
    _watched.update(thread=threading.get_ident(), since=time.time())
    _tick(target)
    watcher = threading.Thread(target=_watch_forever, name='naota-loop-watch', daemon=True)
    watcher.start()
    _watched['started'] = True
    return True


def _tenths(value):
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _one_drop(raw) -> dict:
    item = raw if isinstance(raw, dict) else {}
    return dict(
        code=str(item.get('code', ''))[:20],
        clean=bool(item.get('clean')),
        open_s=_tenths(item.get('open_s')),
        at=_tenths(item.get('at')),
    )


def note_client_drops(body: object) -> None:
    """Remember one page's account of how it lost its socket. Memory stays bounded: the newest
    CLIENT_DROPS reports, at most 10 drops each, short strings only."""
    report_in = body if isinstance(body, dict) else {}
    drops = report_in.get('drops')
    if not isinstance(drops, list):
        drops = []
    offline = _tenths(report_in.get('down_s') or 0)
    entry = {
        'received': time.time(),
        'ua': str(report_in.get('ua') or '')[:200],
        'down_s': 0.0 if offline is None else offline,
        'drops': [_one_drop(d) for d in drops[-10:]],
    }
    with _lock:
        _page_reports.append(entry)


def _newest_first(items) -> list:
    return [dict(item) for item in reversed(items)]


def report() -> dict[str, object]:
    """Recent incidents and slow spots, newest first, for GET /health/loop."""
    with _lock:
        incidents = _newest_first(_incidents)
        pages = _newest_first(_page_reports)
        stamp = _watched['tick']
        lag = time.monotonic() - stamp if stamp else None
        ranked = sorted(_slow_by_place.values(), key=lambda spot: -spot['total_s'])
        slow_top = [dict(spot) for spot in ranked[:15]]
        slow_recent = _newest_first(_slow_latest)
    restarts = _load(_paths['restarts'], [])
    if not isinstance(restarts, list):
        restarts = []
    return dict(
        running=bool(_watched['started']),
        block_s=BLOCK_S,
        lag_s=None if lag is None else round(lag, 3),
        incidents=incidents,
        slow_s=SLOW_S,
        slow_since=_watched['since'] or None,
        slow_top=slow_top,
        slow_recent=slow_recent,
        unclean_restarts=restarts[::-1],
        client_drops=pages,
    )
