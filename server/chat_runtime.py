"""Web chat turns that outlive the WebSocket.

A chat turn is a job owned by the server; a WebSocket is only a viewer that receives its events.
Closing the tab or pressing F5 therefore never cancels a running job.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, Optional

Writer = Callable[[dict], Awaitable[None]]

# Sending to open pages. `publish` used to await every page's send, so one page whose socket died
# silently (phone asleep, Wi-Fi lost, a frozen tab) held its send until TCP gave up, and with it
# the running turn and every other page. Now a send slower than SEND_WAIT_S carries on in the
# background, later events for that page wait in its own backlog (in order), and a page stuck
# longer than STUCK_S or holding BACKLOG_MAX events is dropped: its socket is closed, and the page
# reconnects and resyncs from `hello`.
SEND_WAIT_S = 2.0
STUCK_S = 20.0
BACKLOG_MAX = 500


def _without_content(event: dict) -> dict:
    return {key: value for key, value in event.items() if key != 'content'}


def _xep_hang(backlog: deque, event: dict) -> None:
    """Put `event` in a busy page's backlog, merging a `stream` piece into the stream piece before it.

    Engines stream answers a few characters per event. A page that lags (a phone, a laptop busy
    drawing) used to queue every piece, reach BACKLOG_MAX within seconds, get dropped, reconnect
    and lag again. Two queued pieces of one answer differ only in `content`, so sending them as
    one event loses nothing. The queued dict is replaced by a new one and never edited in place,
    because the same dict can also be waiting in another page's backlog.
    """
    tail = backlog[-1] if backlog else None
    mergeable = (
        event.get('type') == 'stream'
        and isinstance(tail, dict)
        and tail.get('type') == 'stream'
        and _without_content(tail) == _without_content(event)
    )
    if not mergeable:
        backlog.append(event)
        return
    joined = str(tail.get('content') or '') + str(event.get('content') or '')
    backlog[-1] = dict(tail, content=joined)


@dataclass
class _Viewer:
    # One open page: how to send to it, how to close it, the send in flight and its start time,
    # and the events waiting behind that send.
    send: Writer
    close: Optional[Callable[[], None]] = None
    inflight: Optional[asyncio.Future] = None
    inflight_since: float = 0.0
    queue: deque = field(default_factory=deque)


@dataclass
class ChatJob:
    task: asyncio.Task
    tag: str
    text: str = ''
    runtime_task_id: str = ''
    runtime_step_id: str = ''
    # Registration time, and whether Stop cancelled the job (cancel_session, cancel_matching).
    # Both belong to the job itself: whoever holds it (a message queued behind it, the Stop
    # handler) reads them, and nothing per session survives the job.
    started: float = field(default_factory=time.time)
    stopped: bool = False


def _quietly(hook: Optional[Callable], *args) -> None:
    # Host callbacks are bookkeeping: whatever they raise must not reach the runtime or the loop.
    if hook is None:
        return
    try:
        hook(*args)
    except Exception:  # noqa: BLE001
        pass


class ChatRuntime:
    """In-memory registry of chat jobs and of the pages watching them."""

    # Since 16/11/2026 `on_finish(session_id)` runs once per registered job, however it ended
    # (answer, error, Stop, cancel); the host closes the turn's row in turn_ledger.py with it.
    on_finish: Optional[Callable[[str], None]] = None
    # `on_start(session_id, turn)`: a job was registered with the question it answers (`turn=` of
    # register_job: user_mid, user_message, user_text, brain). The host writes the row on_finish
    # later closes.
    on_start: Optional[Callable[[str, dict], None]] = None

    def __init__(self) -> None:
        self._clients: Dict[str, _Viewer] = {}
        self._jobs: Dict[str, ChatJob] = {}

    def add_client(
        self, client_id: str, writer: Writer, on_drop: Optional[Callable[[], None]] = None
    ) -> None:
        """`on_drop()` closes the page's socket if the runtime gives up on it (stuck sends)."""
        self._clients[client_id] = _Viewer(writer, on_drop)

    def remove_client(self, client_id: str) -> None:
        viewer = self._clients.pop(client_id, None)
        if viewer is None:
            return
        viewer.queue.clear()
        running = viewer.inflight
        if running is not None and not running.done():
            running.cancel()

    def _give_up(self, client_id: str, viewer: _Viewer) -> None:
        if self._clients.get(client_id) is not viewer:
            return
        self.remove_client(client_id)
        # The page is gone either way, so a failing close hook does not matter.
        _quietly(viewer.close)

    def _deliver(self, client_id: str, viewer: _Viewer, event: dict) -> asyncio.Future:
        clock = asyncio.get_running_loop()
        sending = asyncio.ensure_future(viewer.send(event))
        viewer.inflight = sending
        viewer.inflight_since = clock.time()

        def after_send(done: asyncio.Future) -> None:
            if not done.cancelled():
                # Fetch the error so a dead socket is not reported as "exception never retrieved".
                done.exception()
            still_current = self._clients.get(client_id) is viewer and viewer.inflight is done
            if not still_current:
                return
            viewer.inflight = None
            if viewer.queue:
                self._deliver(client_id, viewer, viewer.queue.popleft())

        sending.add_done_callback(after_send)
        return sending

    def register_job(
        self,
        session_id: str,
        task: asyncio.Task,
        tag: str,
        runtime_task_id: str = '',
        runtime_step_id: str = '',
        turn: Optional[dict] = None,
    ) -> None:
        job = ChatJob(
            task=task, tag=tag, runtime_task_id=runtime_task_id, runtime_step_id=runtime_step_id
        )
        self._jobs[session_id] = job
        # Nothing has awaited since the task was created, so it cannot have run yet: the ledger
        # row is written before the job is able to finish.
        if turn is not None:
            _quietly(self.on_start, session_id, turn)
        task.add_done_callback(lambda finished: self._job_ended(session_id, finished))

    def _job_ended(self, session_id: str, task: asyncio.Task) -> None:
        """Report a finished job, unless a NEWER job of the same session is already running: the
        ledger row then belongs to that newer turn and the old one must leave it open."""
        current = self._jobs.get(session_id)
        replaced = current is not None and current.task is not task and not current.task.done()
        if not replaced:
            _quietly(self.on_finish, session_id)

    def get_job(self, session_id: str) -> Optional[ChatJob]:
        found = self._jobs.get(session_id)
        if found is not None and found.task.done():
            # A finished job is dropped the first time anyone looks it up.
            del self._jobs[session_id]
            found = None
        return found

    def finish_job(self, session_id: str, task: asyncio.Task) -> None:
        """Forget the job, but only if it is still this task: an old job's callback must not
        remove a newer job of the same session."""
        held = self._jobs.get(session_id)
        if held is not None and held.task is task:
            del self._jobs[session_id]

    @staticmethod
    def _stop(job: ChatJob) -> None:
        job.stopped = True
        running = job.task
        if not running.done():
            running.cancel()

    def cancel_session(self, session_id: str) -> Optional[str]:
        target = self.get_job(session_id)
        if target is None:
            return None
        self._stop(target)
        return target.tag

    def cancel_matching(self, tag_prefix: str) -> list[str]:
        """Cancel every job whose tag starts with the prefix; the tags go back to the caller,
        which kills the matching subprocesses."""
        hit = [job for job in self._jobs.values() if job.tag.startswith(tag_prefix)]
        for job in hit:
            self._stop(job)
        # The entries stay until each job's finally block, so pages still get turn_done.
        return [job.tag for job in hit]

    @staticmethod
    def _summary(session_id: str, job: ChatJob) -> dict:
        entry = dict(session_id=session_id, text=job.text)
        links = (('task_id', job.runtime_task_id), ('step_id', job.runtime_step_id))
        entry.update((name, value) for name, value in links if value)
        return entry

    def snapshot(self) -> list[dict]:
        alive = ((sid, self.get_job(sid)) for sid in list(self._jobs))
        return [self._summary(sid, job) for sid, job in alive if job]

    def _remember(self, event: dict) -> None:
        # Keep the job's text current so a page that reconnects gets the answer so far.
        kind = event.get('type')
        owner = str(event.get('session_id') or '')
        job = self.get_job(owner) if owner else None
        if not job or kind not in ('stream', 'response'):
            return
        content = str(event.get('content') or '')
        job.text = job.text + content if kind == 'stream' else content or job.text

    async def publish(self, event: dict) -> None:
        """Update the snapshot, then hand the event to every page; writers swallow dead-socket errors."""
        self._remember(event)
        if not self._clients:
            return
        moment = asyncio.get_running_loop().time()
        started = []
        for client_id, viewer in list(self._clients.items()):
            busy = viewer.inflight is not None or bool(viewer.queue)
            if not busy:
                started.append(self._deliver(client_id, viewer, event))
                continue
            # Still busy with an earlier event (`pending` only clears once the next backlog item
            # is taken, which keeps the order): wait behind it, or give the page up.
            stuck = not viewer.inflight.done() and moment - viewer.inflight_since > STUCK_S
            if stuck or len(viewer.queue) >= BACKLOG_MAX:
                self._give_up(client_id, viewer)
            else:
                _xep_hang(viewer.queue, event)
        if started:
            # Healthy pages finish well within the wait, so the caller still sees its event
            # delivered when this returns.
            await asyncio.wait(started, timeout=SEND_WAIT_S)
