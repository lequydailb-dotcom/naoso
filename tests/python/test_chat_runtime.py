"""ChatRuntime runs chat jobs on its own; browser tabs only watch them and may come and go."""

import _paths  # noqa: F401
import asyncio
import functools
import sys
from collections import deque

import chat_runtime
from chat_runtime import ChatRuntime


def piece(session_id, text, **extra):
    """One streamed chunk of an answer, as the runtime publishes it."""
    return {'type': 'stream', 'session_id': session_id, 'content': text, **extra}


def collecting_client(events):
    """Client callback that appends each event it gets to `events`."""

    async def on_event(event) -> None:
        events.append(event)

    return on_event


async def blocked_on(event):
    await event.wait()


def sync_test(coroutine_fn):
    """Expose an async scenario to pytest as an ordinary test function."""

    @functools.wraps(coroutine_fn)
    def run_it(*args, **kwargs):
        asyncio.run(coroutine_fn(*args, **kwargs))

    return run_it


@sync_test
async def test_job_survives_client_disconnect_and_replays_snapshot() -> None:
    jobs = ChatRuntime()
    finish_signal = asyncio.Event()
    job = asyncio.create_task(blocked_on(finish_signal))
    jobs.register_job('sid-1', job, 'chat:turn-1')
    jobs.add_client('tab-1', collecting_client([]))

    await jobs.publish(piece('sid-1', 'dang chay'))
    jobs.remove_client('tab-1')

    # The last tab went away. The job must carry on and the text so far must be remembered.
    assert not job.cancelled()
    assert not job.done()
    assert jobs.snapshot() == [{'session_id': 'sid-1', 'text': 'dang chay'}]

    seen_by_new_tab = []
    jobs.add_client('tab-2', collecting_client(seen_by_new_tab))
    await jobs.publish(piece('sid-1', ' tiep'))
    assert seen_by_new_tab[-1]['content'] == ' tiep'
    assert jobs.snapshot() == [{'session_id': 'sid-1', 'text': 'dang chay tiep'}]

    finish_signal.set()
    await job
    jobs.finish_job('sid-1', job)
    assert jobs.snapshot() == []


@sync_test
async def test_stop_cancels_only_selected_session() -> None:
    jobs = ChatRuntime()
    stays_closed = asyncio.Event()
    job_a = asyncio.create_task(blocked_on(stays_closed))
    job_b = asyncio.create_task(blocked_on(stays_closed))
    jobs.register_job('sid-1', job_a, 'chat:first')
    jobs.register_job('sid-2', job_b, 'chat:second')

    assert jobs.cancel_session('sid-1') == 'chat:first'
    await asyncio.sleep(0)
    assert job_a.cancelled()
    assert not job_b.done()

    job_b.cancel()
    await asyncio.gather(job_b, return_exceptions=True)


@sync_test
async def test_slow_page_gets_stream_pieces_folded_not_dropped() -> None:
    """A tab that falls behind during a streamed answer is kept, not disconnected.

    Rather than reaching BACKLOG_MAX and being dropped, its queued chunks of the same answer are
    merged into one event, in order. Nothing other than such chunks is ever merged.
    """
    jobs = ChatRuntime()
    tab_ready = asyncio.Event()
    arrived = []
    disconnects = []

    async def behind_tab(event) -> None:
        await tab_ready.wait()
        arrived.append(event)

    jobs.add_client('phone', behind_tab, lambda: disconnects.append(True))
    chunks = chat_runtime.BACKLOG_MAX * 3
    saved_wait = chat_runtime.SEND_WAIT_S
    chat_runtime.SEND_WAIT_S = 0.001
    try:
        for _ in range(chunks):
            await jobs.publish(piece('s', 'ab', tts=False))
        await jobs.publish({'type': 'tool_call', 'session_id': 's', 'tool': 'Bash'})
        await jobs.publish(piece('s', 'Z', tts=False))
        await jobs.publish(piece('other', 'Q', tts=False))
    finally:
        chat_runtime.SEND_WAIT_S = saved_wait

    tab_ready.set()
    for _ in range(50):
        await asyncio.sleep(0)

    assert not disconnects
    kinds = [event['type'] for event in arrived]
    assert kinds == ['stream', 'stream', 'tool_call', 'stream', 'stream']
    assert arrived[0]['content'] + arrived[1]['content'] == 'ab' * chunks
    tail_same_session, tail_other_session = arrived[3], arrived[4]
    assert (
        tail_same_session['content'] == 'Z'
        and tail_other_session['content'] == 'Q'
        and tail_other_session['session_id'] == 'other'
    )


def test_folding_never_edits_an_event_another_page_holds() -> None:
    enqueue = chat_runtime._xep_hang
    shared = piece('s', 'a')
    other_tab = deque([shared])
    this_tab = deque([shared])

    enqueue(this_tab, piece('s', 'b'))
    assert this_tab[-1]['content'] == 'ab'
    # The merge has to work on a copy: the very same dict is still queued for the other tab.
    assert shared['content'] == 'a' and other_tab[0]['content'] == 'a'

    enqueue(this_tab, piece('s', 'c', tts=True))
    assert len(this_tab) == 2  # a different tts flag keeps the chunks apart


if __name__ == '__main__':
    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
