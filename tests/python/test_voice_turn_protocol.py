"""voice_turn_protocol: a spoken turn is committed once, durably, and a bare "yes" only stays an
acknowledgement when the assistant's last answer asked for nothing."""

from _paths import ROOT, SERVER  # noqa
import tempfile
import unittest
from pathlib import Path
import sessions

ACK = 'Vâng anh hiểu rồi'
EXPLANATION = 'Thời gian chờ là khoảng nghỉ trước khi gửi câu nói.'

# Previous assistant answers after which "yes" must NOT be treated as a plain acknowledgement:
# nothing said yet, a question, a request to confirm, an offer to change something (with or
# without the question mark), and an action that is still pending.
ANSWERS_THAT_NEED_A_REAL_REPLY = [
    '',
    'Anh có muốn xóa không?',
    'Hãy xác nhận để em thực hiện.',
    'Thời gian chờ là 1 giây. Anh muốn đổi không',
    'Thời gian chờ là 10 giây. Anh có cần em đổi thành 20 giây không',
    'Vâng, em đã chuẩn bị thao tác.',
]


def new_session(store):
    return store.get_or_create(None, brain='brain', engine='test', model='test')


class ProtocolTests(unittest.TestCase):
    def load_protocol(self, message=None):
        self.assertTrue((SERVER / 'voice_turn_protocol.py').exists(), message)
        import voice_turn_protocol

        return voice_turn_protocol

    def test_durable_commit_and_answer_request(self):
        protocol = self.load_protocol('voice protocol exists')

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / 'test.db'
            store = sessions.SessionStore(db_path)
            session_id = new_session(store)
            answer_id = store.append_message(session_id, 'assistant', EXPLANATION)
            protocol.note_answer(store, answer_id, EXPLANATION)

            receipt = protocol.commit(store, session_id, 'u1', ACK, 'ack_only')
            self.assertEqual(receipt['response_policy'], 'ack_only')
            self.assertTrue(receipt['created'])
            # The same utterance id again is a no-op, not a second message.
            repeat = protocol.commit(store, session_id, 'u1', ACK, 'ack_only')
            self.assertEqual(repeat['created'], False)
            self.assertEqual(len(store.get_messages(session_id)), 2)

            # An answer can be requested for the committed turn exactly once, and only in its session.
            committed_id = receipt['message_id']
            self.assertEqual(
                protocol.request_answer(store, session_id, committed_id)['content'], ACK
            )
            self.assertIsNone(protocol.request_answer(store, session_id, committed_id))
            self.assertIsNone(protocol.request_answer(store, 'wrong-session', committed_id))

            # The commit survives reopening the database, and the transcript cannot be swapped.
            reopened = sessions.SessionStore(db_path)
            self.assertFalse(protocol.commit(reopened, session_id, 'u1', ACK, 'auto')['created'])
            with self.assertRaises(ValueError):
                protocol.commit(reopened, session_id, 'u1', 'changed transcript', 'auto')
            store._conn.close()
            reopened._conn.close()

    def test_unknown_questions_and_actions_never_ack(self):
        protocol = self.load_protocol()

        with tempfile.TemporaryDirectory() as directory:
            store = sessions.SessionStore(Path(directory) / 'test.db')
            for previous in ANSWERS_THAT_NEED_A_REAL_REPLY:
                session_id = new_session(store)
                if previous:
                    answer_id = store.append_message(session_id, 'assistant', previous)
                    protocol.note_answer(store, answer_id, previous)
                receipt = protocol.commit(store, session_id, 'u', ACK, 'ack_only')
                self.assertEqual(receipt['response_policy'], 'auto', previous)

            # A "yes, but..." carries a request of its own, so it is never just an acknowledgement.
            session_id = new_session(store)
            store.append_message(session_id, 'assistant', 'Thời gian chờ là một khoảng nghỉ.')
            receipt = protocol.commit(
                store, session_id, 'u', 'Vâng nhưng kiểm tra lại giúp anh', 'ack_only'
            )
            self.assertEqual(receipt['response_policy'], 'auto')
            store._conn.close()


if __name__ == '__main__':
    unittest.main()
