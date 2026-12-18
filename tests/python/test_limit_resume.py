"""Re-run a chat turn automatically once the subscription's usage window reopens
(limit_resume.py).

    python tests/run.py limit_resume

What the test enforces: an entry only resumes on its own when the reset time
is KNOWN, it runs exactly ONCE after that time, switching off "continue
automatically" stops it while "Run again now" keeps working, a new message in
the same session cancels the plan, and there is a cap on automatic retries.
Also covered: the session store's `pop_last_message` removes only the trailing
"out of usage" line and never a real answer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-resume-'))

import limit_resume as lr  # noqa: E402
import sessions  # noqa: E402

failed_labels = []


def verify(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def recording_runner(attempts_seen):
    """A resume callback that only notes which attempt number it was called with."""

    async def run(attempt):
        attempts_seen.append(attempt)

    return run


# 1. Known reset: schedule, sleep until reset + grace, run once with attempt=1 --
async def scenario_scheduled():
    registry = lr.LimitResumeRegistry(grace=0.05)
    attempts = []
    now = time.time()
    entry = registry.schedule(
        's1', now + 0.1, recording_runner(attempts), engine='claude-code', notice='Hết lượt'
    )
    verify('scheduled: auto is on', entry.auto and entry.reason == '')
    session_ids = [item['session_id'] for item in registry.snapshot()]
    verify('scheduled: listed in the snapshot', session_ids == ['s1'])
    card = entry.payload(now)
    verify(
        'scheduled: payload has every field the card needs',
        card['resume_at'] > now
        and card['wait_seconds'] >= 0
        and card['engine'] == 'claude-code'
        and card['notice'] == 'Hết lượt'
        and card['max_attempts'] == lr.MAX_ATTEMPTS,
    )
    await asyncio.sleep(0.05)
    verify('scheduled: nothing runs before the time', attempts == [])
    await asyncio.sleep(0.3)
    verify('scheduled: runs exactly once when due, attempt=1', attempts == [1])
    verify(
        'scheduled: removed from the registry after running',
        registry.get('s1') is None and registry.snapshot() == [],
    )


# 2. Unknown reset: nothing scheduled, but "run now" remains ------------------
async def scenario_no_reset_time():
    registry = lr.LimitResumeRegistry(grace=0.01)
    attempts = []
    entry = registry.schedule('s2', 0, recording_runner(attempts), notice='x')
    verify(
        'no reset time: auto off, reason no_reset', (not entry.auto) and entry.reason == 'no_reset'
    )
    verify(
        'no reset time: switching auto on by hand is refused',
        registry.set_auto('s2', True).auto is False,
    )
    await asyncio.sleep(0.05)
    verify('no reset time: never runs on its own', attempts == [])
    ran = await registry.run_now('s2')
    verify('no reset time: run now still works, attempt=1', ran is not None and attempts == [1])
    verify('no reset time: removed after run now', registry.get('s2') is None)


# 3. Auto switched off: no run when due; switched back on: runs ----------------
async def scenario_toggle_auto():
    registry = lr.LimitResumeRegistry(grace=0.01)
    attempts = []
    registry.schedule('s3', time.time() + 0.05, recording_runner(attempts), notice='x')
    entry = registry.set_auto('s3', False)
    verify(
        'off: auto=false, reason=off, entry kept',
        entry and not entry.auto and entry.reason == 'off' and registry.get('s3') is entry,
    )
    await asyncio.sleep(0.15)
    verify('off: does NOT run when due', attempts == [])
    verify(
        'off: snapshot still lists it so the card keeps its run-now button',
        len(registry.snapshot()) == 1,
    )
    registry.set_auto('s3', True)
    await asyncio.sleep(0.1)
    verify('on again after the reset: runs straight away', attempts == [1])


# 4. A new message cancels; rescheduling replaces the old entry ----------------
async def scenario_cancel_and_replace():
    registry = lr.LimitResumeRegistry(grace=0.01)
    first_attempts = []
    now = time.time()
    registry.schedule('s4', now + 0.05, recording_runner(first_attempts), notice='x')
    cancelled = registry.cancel('s4')
    verify(
        'cancel: returns the cancelled entry', cancelled is not None and registry.get('s4') is None
    )
    await asyncio.sleep(0.15)
    verify('cancel: nothing runs', first_attempts == [])

    second_attempts = []
    registry.schedule('s5', now + 10, recording_runner(first_attempts), notice='cũ')
    entry = registry.schedule(
        's5', now + 0.05, recording_runner(second_attempts), notice='mới', attempt=1
    )
    verify(
        'reschedule: the new entry replaces the old one',
        registry.get('s5') is entry and entry.notice == 'mới',
    )
    await asyncio.sleep(0.15)
    verify(
        'reschedule: only the new runner fires, attempt continues (2)',
        first_attempts == [] and second_attempts == [2],
    )


# 5. Attempt cap and a reset too far away --------------------------------------
async def scenario_limits():
    registry = lr.LimitResumeRegistry(grace=0.01, max_wait=60, max_attempts=3)
    attempts = []
    now = time.time()
    entry = registry.schedule('s6', now + 0.05, recording_runner(attempts), attempt=3)
    verify(
        'attempt cap: attempt=3 is not scheduled again',
        not entry.auto and entry.reason == 'max_attempts',
    )
    entry = registry.schedule('s7', now + 3600, recording_runner(attempts))
    verify('too far: not scheduled, reason too_far', not entry.auto and entry.reason == 'too_far')
    await asyncio.sleep(0.1)
    verify('cap / too far: nothing runs', attempts == [])


# 6. Unknown sessions -----------------------------------------------------------
async def scenario_unknown_session():
    registry = lr.LimitResumeRegistry()
    verify('run_now on an unknown session: None', await registry.run_now('khong-co') is None)
    verify('set_auto on an unknown session: None', registry.set_auto('khong-co', True) is None)


for scenario in (
    scenario_scheduled,
    scenario_no_reset_time,
    scenario_toggle_auto,
    scenario_cancel_and_replace,
    scenario_limits,
    scenario_unknown_session,
):
    asyncio.run(scenario())


# 7. Session store: remove only the trailing "out of usage" line ----------------
LIMIT_LINE = 'Hết lượt Claude Code.'
db_file = Path(tempfile.mkdtemp(prefix='naota-resume-db-')) / 's.db'
store = sessions.SessionStore(db_file)
session_id = store.create_session(brain='brain')
store.append_message(session_id, 'user', 'Doanh thu tháng này?')
store.append_message(session_id, 'assistant', LIMIT_LINE)

verify(
    'pop: wrong content is not removed',
    store.pop_last_message(session_id, 'assistant', 'khác') is False,
)
verify('pop: wrong role is not removed', store.pop_last_message(session_id, 'user') is False)
verify(
    'pop: matching role and content is removed',
    store.pop_last_message(session_id, 'assistant', LIMIT_LINE) is True,
)
remaining_roles = [message['role'] for message in store.get_messages(session_id)]
verify('pop: only the user message is left', remaining_roles == ['user'])
verify(
    'pop: msg_count drops with it',
    (store.get_session(session_id) or {}).get('msg_count') == 1,
)
verify(
    'pop: an unknown session does not crash',
    store.pop_last_message('khong-co', 'assistant') is False,
)

if failed_labels:
    print(f'\n{len(failed_labels)} FAIL: {failed_labels}')
    raise SystemExit(1)
print('\nOK tất cả')
