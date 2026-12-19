"""Thread rotation for Claude is driven by the size of one top-level request.

A tool loop sends many requests in a row; adding them up would make every long turn look
like an overflowing thread, so only the latest root request may count.
"""

import _paths  # noqa: F401
import tempfile
import unittest
from pathlib import Path

from claude_agent_sdk import AssistantMessage

import claude_cli
import claude_sdk_engine
import compaction

ENGINE = 'claude-code'
ONE_REQUEST = 160000
STALE_TOTAL = 1200000


def context_frames(usage, parent=None):
    """Feed one assistant message through the mapper and keep only its context frames."""
    message = AssistantMessage(content=[], model='test', usage=usage, parent_tool_use_id=parent)
    frames, _ = claude_sdk_engine.map_message(message)
    return [frame for frame in frames if frame.get('type') == 'request_context']


def frame_of(tokens):
    return [{'type': 'request_context', 'input_tokens': tokens}]


class ClaudeRequestContextTests(unittest.TestCase):
    def setUp(self) -> None:
        # The CLI caches its counters per process; start every case from zero.
        claude_cli._cai_dem_cache()

    def test_uses_all_input_components_of_root_request(self) -> None:
        usage = {
            'cache_creation_input_tokens': 30,
            'cache_read_input_tokens': 80,
            'input_tokens': 20,
        }
        # Fresh, cached and cache-written input all occupy the window: 20 + 80 + 30.
        self.assertEqual(context_frames(usage), frame_of(130))

    def test_subagent_and_invalid_usage_are_not_context(self) -> None:
        # A sub-agent request lives in its own window, so it reports nothing here.
        self.assertEqual(context_frames({'input_tokens': 999}, parent='tool-id'), [])
        broken_usages = (None, {'input_tokens': -1}, {'input_tokens': True})
        for usage in broken_usages:
            self.assertEqual(context_frames(usage), frame_of(0))

    def test_last_request_not_loop_total_controls_rotation(self) -> None:
        loop_sizes = []
        for _ in range(8):
            loop_sizes.append(context_frames({'input_tokens': ONE_REQUEST})[0]['input_tokens'])
        # The sum would blow past the limit, yet the thread itself is still small.
        self.assertGreater(sum(loop_sizes), compaction.SUBSCRIPTION_THREAD_MAX_TOKENS)
        self.assertFalse(compaction.nen_mach_thue_bao(loop_sizes[-1]))

    def test_rotation_and_prewarm_use_same_context_with_fallback(self) -> None:
        session_row = {
            'last_context_input_tokens': ONE_REQUEST,
            'last_context_provider': ENGINE,
            'last_input_tokens': STALE_TOTAL,
        }
        measured = compaction.subscription_context_tokens(session_row, ENGINE)
        self.assertEqual(measured, ONE_REQUEST)
        self.assertFalse(compaction.nen_mach_thue_bao(measured, msg_count=11, rotated_at=0))
        self.assertFalse(compaction.next_turn_rotates(measured, 10, 0))

        # A figure recorded by another engine is not ours: fall back to the old total.
        session_row['last_context_provider'] = 'codex'
        self.assertEqual(compaction.subscription_context_tokens(session_row, ENGINE), STALE_TOTAL)
        self.assertTrue(compaction.next_turn_rotates(STALE_TOTAL, 10, 0))

    def test_invalid_legacy_token_count_does_not_crash_rotation(self) -> None:
        legacy_row = {'last_input_tokens': 'invalid'}
        measured = compaction.subscription_context_tokens(legacy_row, ENGINE)
        self.assertFalse(compaction.nen_mach_thue_bao(measured))

    def test_context_follows_claude_thread(self) -> None:
        from sessions import SessionStore

        def stored_context(store, session_id):
            return store.get_session(session_id)['last_context_input_tokens']

        with tempfile.TemporaryDirectory() as workdir:
            store = SessionStore(Path(workdir) / 'sessions.db')
            try:
                session_id = store.create_session()
                store.set_cli_session_id(session_id, 'thread-one')
                store.set_last_context_input_tokens(session_id, ONE_REQUEST, ENGINE)

                # Re-attaching the same thread keeps its measured size.
                store.set_cli_session_id(session_id, 'thread-one')
                self.assertEqual(stored_context(store, session_id), ONE_REQUEST)

                # A different thread starts empty.
                store.set_cli_session_id(session_id, 'thread-two')
                self.assertEqual(stored_context(store, session_id), 0)

                # Dropping the thread drops the figure too.
                store.set_last_context_input_tokens(session_id, ONE_REQUEST, ENGINE)
                store.clear_cli_session_id(session_id)
                self.assertEqual(stored_context(store, session_id), 0)

                # Clearing native threads while keeping only Codex also resets it.
                store.set_cli_session_id(session_id, 'thread-three')
                store.set_last_context_input_tokens(session_id, ONE_REQUEST, ENGINE)
                store.clear_native_threads(session_id, keep='codex')
                self.assertEqual(stored_context(store, session_id), 0)
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
