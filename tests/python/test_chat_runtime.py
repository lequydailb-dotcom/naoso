"""ChatRuntime keeps chat jobs alive independently of the browser tabs watching them."""

import _paths  # noqa: F401
import asyncio

from chat_runtime import ChatRuntime


def stream_piece(session_id, text, **extra):
    return {'type': 'stream', 'session_id': session_id, 'content': text, **extra}


def recorder(sink):
    """A client callback that just remembers every event it is handed."""

    async def deliver(event) -> None:
        sink.append(event)

    return deliver


async def wait_forever(gate):
    await gate.wait()


def test_job_survives_client_disconnect_and_replays_snapshot() -> None:
    async def scenario() -> None:
        runtime = ChatRuntime()
        finish_gate = asyncio.Event()
        first_tab_events = []
        job = asyncio.create_task(wait_forever(finish_gate))
        runtime.register_job('sid-1', job, 'chat:turn-1')
        runtime.add_client('tab-1', recorder(first_tab_events))

        await runtime.publish(stream_piece('sid-1', 'dang chay'))
        runtime.remove_client('tab-1')

        # Closing the only tab must not stop the work, and the partial text is kept.
        assert not job.cancelled()
        assert not job.done()
        assert runtime.snapshot() == [{'session_id': 'sid-1', 'text': 'dang chay'}]

        second_tab_events = []
        runtime.add_client('tab-2', recorder(second_tab_events))
        await runtime.publish(stream_piece('sid-1', ' tiep'))
        assert second_tab_events[-1]['content'] == ' tiep'
        assert runtime.snapshot() == [{'session_id': 'sid-1', 'text': 'dang chay tiep'}]

        finish_gate.set()
        await job
        runtime.finish_job('sid-1', job)
        assert runtime.snapshot() == []

    asyncio.run(scenario())


def test_stop_cancels_only_selected_session() -> None:
    async def scenario() -> None:
        runtime = ChatRuntime()
        never_open = asyncio.Event()
        job_one = asyncio.create_task(wait_forever(never_open))
        job_two = asyncio.create_task(wait_forever(never_open))
        runtime.register_job('sid-1', job_one, 'chat:first')
        runtime.register_job('sid-2', job_two, 'chat:second')

        assert runtime.cancel_session('sid-1') == 'chat:first'
        await asyncio.sleep(0)
        assert job_one.cancelled()
        assert not job_two.done()

        job_two.cancel()
        await asyncio.gather(job_two, return_exceptions=True)

    asyncio.run(scenario())


def test_slow_page_gets_stream_pieces_folded_not_dropped() -> None:
    """A tab that lags while an answer streams piece by piece stays connected.

    Instead of hitting BACKLOG_MAX and being cut off, the waiting pieces of the same
    answer are joined into one event in their original order; nothing else is joined.
    """
    import chat_runtime as cr

    async def scenario() -> None:
        runtime = ChatRuntime()
        unblock = asyncio.Event()
        delivered = []
        drop_calls = []

        async def lagging_tab(event) -> None:
            await unblock.wait()
            delivered.append(event)

        runtime.add_client('phone', lagging_tab, lambda: drop_calls.append(True))
        piece_count = cr.BACKLOG_MAX * 3
        normal_wait = cr.SEND_WAIT_S
        cr.SEND_WAIT_S = 0.001
        try:
            for _ in range(piece_count):
                await runtime.publish(stream_piece('s', 'ab', tts=False))
            await runtime.publish({'type': 'tool_call', 'session_id': 's', 'tool': 'Bash'})
            await runtime.publish(stream_piece('s', 'Z', tts=False))
            await runtime.publish(stream_piece('other', 'Q', tts=False))
        finally:
            cr.SEND_WAIT_S = normal_wait

        unblock.set()
        for _ in range(50):
            await asyncio.sleep(0)

        assert not drop_calls
        expected_kinds = ['stream', 'stream', 'tool_call', 'stream', 'stream']
        assert [event['type'] for event in delivered] == expected_kinds
        assert delivered[0]['content'] + delivered[1]['content'] == 'ab' * piece_count
        after_tool, other_session = delivered[3], delivered[4]
        assert (
            after_tool['content'] == 'Z'
            and other_session['content'] == 'Q'
            and other_session['session_id'] == 'other'
        )

    asyncio.run(scenario())


def test_folding_never_edits_an_event_another_page_holds() -> None:
    from collections import deque

    from chat_runtime import _xep_hang

    shared_event = stream_piece('s', 'a')
    neighbour_queue = deque([shared_event])
    own_queue = deque([shared_event])

    _xep_hang(own_queue, stream_piece('s', 'b'))
    assert own_queue[-1]['content'] == 'ab'
    # Joining must copy, because the same dict object sits in another tab's queue.
    assert shared_event['content'] == 'a' and neighbour_queue[0]['content'] == 'a'

    _xep_hang(own_queue, stream_piece('s', 'c', tts=True))
    assert len(own_queue) == 2  # the tts flag differs, so the pieces stay separate


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
