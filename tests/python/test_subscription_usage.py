"""Codex usage accounting: repeated events and turn totals must not pass for context size."""

from _paths import ROOT, SERVER
import ast
import contextlib
import tempfile
import unittest
from pathlib import Path
from subscription_usage import CodexUsage

ZERO_BASELINE = {'input': 0, 'cache': 0, 'output': 0}


def usage_event(last_input, total_input, cached=0):
    """One token-usage notification as the Codex app-server sends it."""
    return {
        'last': {'inputTokens': last_input, 'cachedInputTokens': cached, 'outputTokens': 10},
        'total': {
            'inputTokens': total_input,
            'cachedInputTokens': cached,
            'outputTokens': total_input // last_input * 10,
        },
    }


@contextlib.contextmanager
def session_store(db_name='sessions.db'):
    from sessions import SessionStore

    with tempfile.TemporaryDirectory() as tmp:
        db = SessionStore(Path(tmp) / db_name)
        try:
            yield db
        finally:
            db.close()


def main_source():
    return (ROOT / 'server/main.py').read_text(encoding='utf-8')


class CodexUsageAccounting(unittest.TestCase):
    def test_old_turn_totals_stay_out_of_context_column(self):
        from sessions import SessionStore

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'sessions.db'
            first_open = SessionStore(db_path)
            session_id = first_open.create_session()
            first_open.set_last_input_tokens(session_id, 400000)
            first_open.close()

            # Reopening runs the migration; the old total must not be copied into the context field.
            reopened = SessionStore(db_path)
            try:
                row = reopened.get_session(session_id)
                self.assertEqual(row['last_input_tokens'], 400000)
                self.assertEqual(row['last_context_input_tokens'], 0)
                self.assertEqual(row['last_context_provider'], '')
                reopened.set_last_context_input_tokens(session_id, 5000)
                row = reopened.get_session(session_id)
                self.assertEqual(row['last_context_input_tokens'], 5000)
                self.assertEqual(row['last_context_provider'], 'codex')
            finally:
                reopened.close()

    def test_repeated_notification_is_one_request(self):
        tracker = CodexUsage(dict(ZERO_BASELINE))
        for _ in range(2):
            tracker.observe(usage_event(5000, 5000, 4000))
        summary = tracker.summary
        self.assertEqual(summary()['usage_event_count'], 2)
        self.assertEqual(summary()['request_count'], 1)
        self.assertEqual(summary()['uncached'], 1000)

    def test_last_request_size_does_not_grow_with_turn_total(self):
        tracker = CodexUsage(dict(ZERO_BASELINE))
        for step in range(1, 21):
            tracker.observe(usage_event(5000, step * 5000))
        self.assertEqual(tracker.input, 100000)
        self.assertEqual(tracker.last_input, 5000)
        self.assertEqual(tracker.summary()['request_count'], 20)

    def test_resumed_thread_without_baseline_is_not_complete(self):
        tracker = CodexUsage()
        tracker.observe(usage_event(5000, 100000))
        self.assertIsNone(tracker.summary()['request_count'])
        self.assertFalse(tracker.summary()['complete'])
        self.assertEqual(tracker.last_input, 5000)

    def test_one_event_covering_several_requests_gives_no_count(self):
        tracker = CodexUsage(dict(ZERO_BASELINE))
        tracker.observe(usage_event(5000, 15000))
        self.assertEqual(tracker.input, 15000)
        self.assertIsNone(tracker.summary()['request_count'])

    def test_rotation_uses_measured_context_then_turn_total(self):
        source = main_source()
        block_start = source.index(
            '                _codex_do = _row0.get("last_context_provider") == "codex"'
        )
        block_end = source.index(
            '                ccli.session_id = stored_codex_thread or None', block_start
        )
        rotation_block = source[block_start:block_end]
        self.assertIn('last_context_input_tokens', rotation_block)
        self.assertIn('last_input_tokens', rotation_block)  # used when no measurement exists
        self.assertIn(
            'compaction.nen_mach_thue_bao(\n                        _codex_ctx,', rotation_block
        )

    def test_rotation_has_no_opt_in_gate(self):
        # A past change hid every rotation behind an opt-in and a compact_summary that subscription
        # engines never receive. The owner decided rotation stays on.
        source = main_source()
        self.assertNotIn('subscription_thread_rotation_mode', source)

        def is_rotation_call(node):
            return (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'nen_mach_thue_bao'
            )

        rotation_calls = [node for node in ast.walk(ast.parse(source)) if is_rotation_call(node)]
        self.assertGreaterEqual(len(rotation_calls), 3)

    def test_new_or_cleared_thread_resets_measurement(self):
        def measured(db, session_id):
            return db.get_session(session_id)['last_context_input_tokens']

        with session_store() as db:
            session_id = db.create_session(engine='codex')
            db.set_codex_thread_id(session_id, 'native-1')
            db.set_last_context_input_tokens(session_id, 7000)
            # Setting the same thread id again keeps the number.
            db.set_codex_thread_id(session_id, 'native-1')
            self.assertEqual(measured(db, session_id), 7000)
            # A different thread starts from zero.
            db.set_codex_thread_id(session_id, 'native-2')
            self.assertEqual(measured(db, session_id), 0)

            db.set_last_context_input_tokens(session_id, 8000)
            db.clear_native_threads(session_id, keep='cli')
            self.assertEqual(measured(db, session_id), 0)
            self.assertIsNone(db.get_session(session_id)['codex_thread_id'])

            db.set_codex_thread_id(session_id, 'native-3')
            db.set_last_context_input_tokens(session_id, 9000)
            db.clear_codex_thread_id(session_id)
            self.assertEqual(measured(db, session_id), 0)

            db.set_last_context_input_tokens(session_id, 9000)
            db.clear_last_context_input_tokens(session_id)
            self.assertEqual(db.get_session(session_id)['last_context_provider'], '')

    def test_deleting_session_removes_its_measurement(self):
        with session_store() as db:
            session_id = db.create_session(engine='codex')
            db.set_last_context_input_tokens(session_id, 7000)
            db.delete(session_id)
            leftover_rows = db._conn.execute(
                'SELECT COUNT(*) FROM subscription_request_context WHERE session_id=?',
                (session_id,),
            ).fetchone()[0]
            self.assertEqual(leftover_rows, 0)


if __name__ == '__main__':
    unittest.main()
