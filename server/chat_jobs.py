"""Chat turns that run in the background: start one now, fetch its answer later.

A plain `POST /chat` holds the HTTP request open for the whole turn, which for an agent using
skills and web tools is often 2 to 5 minutes. Serverless callers pay for that idle wait, and a
dropped connection throws away an answer Naota had already produced. `POST /chat/jobs` runs the
very same turn as a background task and answers at once with a job id. `GET /chat/jobs/{id}`
then reports the status and, once the turn is over, exactly the payload `/chat` would have sent.

Guarantees of this module:
- Every job has an `owner` (one API token, or the signed-in owner). Asking for someone else's id
  gives nothing, so the route can answer 404 just as it does for an id that never existed.
- An owner has at most `MAX_RUNNING_PER_OWNER` jobs running. `/chat` limited itself with one open
  connection per turn; without a cap a script could launch a hundred agent turns per second.
- A conversation lane (session plus agent) runs one job at a time, because two turns writing the
  same session at once would scramble its history.
- Finished jobs are kept `JOB_TTL` seconds and at most `MAX_STORED` of them, in a single JSON file
  under STATE_DIR, so that file cannot grow without end.
- A job found "running" after a restart is reported as an error: its task died with the previous
  process, and the caller has to send the message again.

There is no callback URL on purpose. Letting Naota POST to an address chosen by the caller is a
server-side request forgery risk that needs a review of its own (private ranges, signed bodies);
polling does the job.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

JOB_TTL = 24 * 3600
MAX_RUNNING_PER_OWNER = 4
MAX_STORED = 500
# Identifies this server process. A running job stamped with another boot id lost its task to a
# restart.
BOOT_ID = secrets.token_hex(8)

RESTART_ERROR = 'interrupted by a server restart, send the message again'

# Fields of a successful `/chat` payload that a finished job keeps.
_KEPT_FIELDS = ('text', 'session', 'files', 'ctx_path')

Runner = Callable[[], Awaitable[dict]]


def _running(job: dict) -> bool:
    return job.get('status') == 'running'


def _end_time(job: dict) -> float:
    return float(job.get('finished_at') or 0)


def _expired(job: dict, now: float) -> bool:
    """A finished job past its keep time; running jobs never expire."""
    return not _running(job) and now - _end_time(job) > JOB_TTL


def _outcome(payload) -> dict:
    """The fields a finished job stores, taken from the `/chat` payload its runner returned."""
    if not isinstance(payload, dict):
        raise TypeError('runner returned no payload')
    if not payload.get('ok'):
        # A failed turn comes back from /chat as 200 with ok=false and the reason in `text`.
        reason = str(payload.get('text') or 'turn failed')
        return {
            'status': 'error',
            'error': reason,
            'result': {'session': payload.get('session') or ''},
        }
    return {'status': 'done', 'result': {field: payload.get(field) for field in _KEPT_FIELDS}}


class ChatJobs:
    """Job store plus the background tasks that finish the jobs. A server has exactly one."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        # Filled from the file on first access.
        self._jobs = None
        # The loop keeps only weak references to tasks, so hold them here until they are done.
        self._tasks = set()

    # Storage

    def _read_file(self) -> dict:
        """Jobs saved on disk; a missing, unreadable or malformed file counts as empty."""
        try:
            raw = self.path.read_text(encoding='utf-8') if self.path.exists() else ''
            stored = json.loads(raw) if raw else {}
        except (OSError, ValueError):
            return {}
        if not isinstance(stored, dict):
            return {}
        return {key: value for key, value in stored.items() if isinstance(value, dict)}

    def _loaded(self) -> dict:
        """The job table, read once; jobs orphaned by a restart are closed as errors on the way."""
        if self._jobs is not None:
            return self._jobs
        self._jobs = self._read_file()
        stamp = time.time()
        for job in self._jobs.values():
            if _running(job) and job.get('boot') != BOOT_ID:
                job.update(status='error', error=RESTART_ERROR, finished_at=stamp)
        self._trim(stamp)
        self._persist()
        return self._jobs

    def _persist(self) -> None:
        """Write the table through a temporary file so a crash never leaves half a file."""
        temporary = self.path.with_name(self.path.name + '.tmp')
        encoded = json.dumps(self._jobs or {}, ensure_ascii=False)
        try:
            temporary.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(encoded, encoding='utf-8')
            os.replace(temporary, self.path)
        except OSError:
            # The in-memory table still serves requests; only a restart would forget these jobs.
            return

    def _trim(self, now: float) -> None:
        """Forget expired jobs, then the oldest finished ones while more than MAX_STORED remain."""
        table = self._jobs or {}
        for key in [key for key, job in table.items() if _expired(job, now)]:
            del table[key]
        excess = len(table) - MAX_STORED
        if excess > 0:
            finished = [
                (job.get('finished_at') or 0, key)
                for key, job in table.items()
                if not _running(job)
            ]
            for _stamp, key in sorted(finished)[:excess]:
                del table[key]

    # Interface

    def start(self, owner: str, lane: str, runner: Runner):
        """Launch `runner` in the background. Returns (job_id, "") or ("", reason).

        `reason` is "busy_owner" when the owner already runs the maximum number of jobs, or
        "busy_lane" when this conversation has one running. `runner` yields the `/chat` payload.
        """
        created = time.time()
        with self._lock:
            table = self._loaded()
            running = [job for job in table.values() if _running(job)]
            mine = sum(1 for job in running if job.get('owner') == owner)
            if mine >= MAX_RUNNING_PER_OWNER:
                return '', 'busy_owner'
            if any(job.get('lane') == lane for job in running):
                return '', 'busy_lane'
            job_id = f'cj_{secrets.token_urlsafe(16)}'
            table[job_id] = dict(
                owner=owner,
                lane=lane,
                status='running',
                boot=BOOT_ID,
                created_at=created,
                finished_at=None,
            )
            self._trim(created)
            self._persist()
        task = asyncio.get_running_loop().create_task(self._run(job_id, runner))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job_id, ''

    async def _run(self, job_id: str, runner: Runner) -> None:
        try:
            payload = await runner()
            result = _outcome(payload)
        except asyncio.CancelledError:
            self._settle(job_id, {'status': 'error', 'error': 'cancelled'})
            raise
        except Exception as exc:  # noqa: BLE001 - record the cause instead of a job stuck "running"
            result = {'status': 'error', 'error': f'{type(exc).__name__}: {exc}'}
        self._settle(job_id, result)

    def _settle(self, job_id: str, update: dict) -> None:
        """Store a job's final state with its finish time, unless the job was trimmed meanwhile."""
        with self._lock:
            job = self._loaded().get(job_id)
            if job is not None:
                job.update(update, finished_at=time.time())
                self._persist()

    def get(self, owner: str, job_id: str) -> dict | None:
        """What the caller may see of a job; None when unknown, expired or someone else's."""
        with self._lock:
            job = self._loaded().get(str(job_id or ''))
            if not job:
                return None
            same_owner = secrets.compare_digest(str(job.get('owner') or ''), str(owner or ''))
            if not same_owner or _expired(job, time.time()):
                return None
            state = job.get('status')
            public = dict(
                job_id=job_id,
                status=state,
                created_at=job.get('created_at'),
                finished_at=job.get('finished_at'),
            )
            if state == 'error':
                public['error'] = job.get('error') or ''
            if state in ('done', 'error'):
                public.update(job.get('result') or {})
            return public
