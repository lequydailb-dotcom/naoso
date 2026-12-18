"""Since 2026-11-05, reading a chat does not wait behind writes to the session store.

Reads used to borrow the one write connection and its lock, so opening a chat stalled while any
write was in progress (a turn saving its reply, a bot logging a message). With WAL, each thread
now reads over a connection of its own and only writers take the lock. With the DELETE journal
mode the store keeps using the shared connection.
"""

from _paths import ROOT, SERVER  # noqa
import gc
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

import sessions


def run_in_threads(target, count):
    workers = [threading.Thread(target=target) for _ in range(count)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()


def without_tool_calls(messages):
    return [{key: value for key, value in msg.items() if key != 'tool_calls'} for msg in messages]


class SessionStoreReaders(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = sessions.SessionStore(Path(self._tmp.name) / 's.db')

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def new_session(self):
        return self.db.get_or_create(None, brain='brain', engine='t', model='t')

    def test_reader_skips_held_write_lock(self):
        session_id = self.new_session()
        self.db.append_message(session_id, 'user', 'hello')
        self.assertTrue(self.db._wal, 'a fresh store on a local disk runs in WAL mode')

        # Another thread sits on the write lock, like a write that takes a long time.
        lock_taken = threading.Event()
        let_go = threading.Event()

        def sit_on_lock():
            with self.db._lock:
                lock_taken.set()
                let_go.wait(5)

        blocker = threading.Thread(target=sit_on_lock)
        blocker.start()
        lock_taken.wait(5)
        try:
            started = time.monotonic()
            page = self.db.get_messages_page(session_id, limit=30)
            session_row = self.db.get_session(session_id)
            elapsed_ms = (time.monotonic() - started) * 1000
        finally:
            let_go.set()
            blocker.join()
        self.assertEqual([msg['content'] for msg in page['messages']], ['hello'])
        self.assertEqual(session_row['id'], session_id)
        self.assertLess(
            elapsed_ms, 1000, 'the read went through its own connection, not the locked one'
        )

    def test_reader_sees_fresh_write(self):
        session_id = self.new_session()
        self.db.get_messages_page(session_id, limit=30)  # makes this thread open its reader first
        self.db.append_message(session_id, 'assistant', 'answer')
        self.assertEqual(self.db.count_messages(session_id), 1)
        newest = self.db.get_messages_page(session_id, limit=30)['messages'][-1]
        self.assertEqual(newest['content'], 'answer')

    def test_reader_per_thread_closed_on_close(self):
        session_id = self.new_session()
        readers_seen = []

        def read_once():
            self.db.get_session(session_id)
            readers_seen.append(self.db._rlocal.conn)

        run_in_threads(read_once, 3)
        self.assertEqual(len({id(conn) for conn in readers_seen}), 3)
        self.assertNotIn(self.db._conn, readers_seen)
        self.db.close()
        self.assertEqual(len(self.db._rconns), 0)
        self.assertIsNone(self.db._read_conn(), 'a closed store hands out no reader')
        # tearDown will close a second time, which has to be harmless.

    def test_ended_thread_releases_reader(self):
        session_id = self.new_session()
        for _ in range(5):
            run_in_threads(lambda: self.db.get_session(session_id), 1)
        gc.collect()
        self.assertLessEqual(len(self.db._rconns), 1, 'readers of ended threads are released')

    def test_reader_cannot_write(self):
        session_id = self.new_session()
        self.db.get_session(session_id)
        with self.assertRaises(sqlite3.OperationalError):
            self.db._rlocal.conn.execute('DELETE FROM sessions')

    def test_delete_journal_uses_shared_connection(self):
        self.db._wal = False
        session_id = self.new_session()
        self.assertIsNone(self.db._read_conn())
        self.assertEqual(self.db.get_session(session_id)['id'], session_id)

    def test_light_page_omits_tool_calls(self):
        """The chat view asks with tools=0 for speed. Tool call payloads, often most of the stored
        bytes, are skipped then; the remaining fields, their order and has_more do not change."""
        session_id = self.new_session()
        for turn in range(4):
            self.db.append_message(session_id, 'user', f'q{turn}')
            self.db.append_message(
                session_id,
                'assistant',
                f'a{turn}',
                tool_calls=[{'name': 'read', 'output': 'x' * 5000}],
            )
        full = self.db.get_messages_page(session_id, limit=3)
        light = self.db.get_messages_page(session_id, limit=3, with_tools=False)
        self.assertTrue(
            any(msg.get('tool_calls') for msg in full['messages']),
            'the default still carries tool calls',
        )
        self.assertFalse(any('tool_calls' in msg for msg in light['messages']))
        self.assertEqual(without_tool_calls(full['messages']), light['messages'])
        self.assertEqual(full['has_more'], light['has_more'])

        oldest_shown = light['messages'][0]
        earlier = self.db.get_messages_page(
            session_id,
            limit=3,
            with_tools=False,
            before=(oldest_shown['ts'], oldest_shown['id']),
        )
        self.assertEqual(len(earlier['messages']), 3)
        self.assertFalse(any('tool_calls' in msg for msg in earlier['messages']))

    def test_routes_forward_tools_flag(self):
        main_py = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
        expected_lines = (
            'def sessions_get(session_id: str, limit: int = Query(0), tools: int = Query(1)):',
            'store.get_messages_page(session_id, limit=limit, with_tools=bool(tools))',
            'before=cursor, with_tools=bool(tools)',
        )
        for line in expected_lines:
            self.assertIn(line, main_py)


if __name__ == '__main__':
    unittest.main()
