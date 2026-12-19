"""Drive main.py's real WS receive loop against SQLite, with the engine and network faked out.

A voice utterance retried with the same id must map onto one saved message, an answer request
must run the brain once for that message, and a different transcript reusing the id is refused.
"""

from _paths import ROOT, SERVER  # noqa
import ast
import asyncio
import json
import sys
import tempfile
import types
import unittest
import uuid
from pathlib import Path
import sessions
import voice_turn_protocol as vp

ANSWER = 'Thời gian chờ là khoảng nghỉ trước khi gửi câu nói.'


class SocketClosed(Exception):
    """Raised by the fake socket once its queued frames run out, which ends the loop."""


def _mentions(node, predicate):
    return any(predicate(child) for child in ast.walk(node))


def compile_receive_loop(namespace):
    """Wrap the voice-aware `while` receive loop of main.py in `async def receive()`."""
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    loop = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.While)
        and _mentions(node, lambda c: isinstance(c, ast.Attribute) and c.attr == 'receive_text')
        and _mentions(node, lambda c: isinstance(c, ast.Constant) and c.value == 'voice_answer')
    )
    no_args = ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[])
    wrapper = ast.AsyncFunctionDef(name='receive', args=no_args, body=[loop], decorator_list=[])
    module = ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[]))
    exec(compile(module, 'production-ws', 'exec'), namespace)
    return namespace


class VoiceProtocolWS(unittest.IsolatedAsyncioTestCase):
    async def test_retry_ack_and_answer_request_use_one_saved_message(self):
        with tempfile.TemporaryDirectory() as workdir:
            store = sessions.SessionStore(Path(workdir) / 'sessions.db')
            self.addCleanup(store._conn.close)
            sid = store.get_or_create(None, brain='brain', engine='test', model='test')
            vp.note_answer(store, store.append_message(sid, 'assistant', ANSWER), ANSWER)
            utterance = {
                'session_id': sid,
                'voice': True,
                'utterance_id': 'u1',
                'message': '[context]\nVâng anh hiểu rồi',
                'voice_text': 'Vâng anh hiểu rồi',
                'response_policy': 'ack_only',
            }
            frames = []
            brain_inputs = []
            jobs = {}
            inbound = [utterance, utterance]

            class QueueSocket:
                async def receive_text(self):
                    if inbound:
                        return json.dumps(inbound.pop(0))
                    raise SocketClosed()

            async def record_frame(frame):
                frames.append(frame)

            async def fake_run_turn(turn_sid, text, *args, **kwargs):
                brain_inputs.append(text)
                reply = {'type': 'response', 'session_id': turn_sid, 'content': 'Vâng anh.'}
                frames.append(vp.frame(reply))
                jobs.pop(turn_sid, None)

            runtime = types.SimpleNamespace(
                get_job=lambda job_sid: jobs.get(job_sid),
                register_job=lambda job_sid, task, *a, **k: jobs.update({job_sid: task}),
            )
            namespace = compile_receive_loop(
                dict(
                    _real_ws=QueueSocket(),
                    json=json,
                    store=store,
                    voice_turn_protocol=vp,
                    _CHAT_RUNTIME=runtime,
                    cfgmod=types.SimpleNamespace(read_settings=lambda: {'model': {}}),
                    _chat_provider_for_session=lambda *a: ('test', 'api', 'key', 'test'),
                    _brain_key=lambda x: x,
                    _cung_brain=lambda a, b: a == b,
                    _brain_ui_value=lambda x: x,
                    _brain_root=lambda x: x,
                    Path=Path,
                    send_raw=record_frame,
                    send_client=record_frame,
                    sys=sys,
                    uuid=uuid,
                    limit_resume=types.SimpleNamespace(
                        REGISTRY=types.SimpleNamespace(cancel=lambda job_sid: False)
                    ),
                    _CONTEXT_RUNTIME=types.SimpleNamespace(start_turn=lambda *a: None),
                    workflow_chat=types.SimpleNamespace(persona_cua_phien=lambda r: None),
                    voice_brain=types.SimpleNamespace(config_from_settings=lambda s: None),
                    _bao_lan_nhanh_bo_qua=lambda *a: None,
                    asyncio=asyncio,
                    run_turn=fake_run_turn,
                    _NOI_TIEP_WEB={},
                )
            )

            async def drain_socket():
                with self.assertRaises(SocketClosed):
                    await namespace['receive']()

            async def finish_jobs():
                await asyncio.gather(*list(jobs.values()))

            try:
                await drain_socket()
                self.assertEqual(len(store.get_messages(sid)), 2)
                self.assertEqual(brain_inputs, [])
                receipts = [frame for frame in frames if frame['type'] == 'voice_receipt']
                self.assertEqual([receipt['created'] for receipt in receipts], [True, False])
                saved_id = receipts[0]['message_id']
                newest = store.get_messages_page(sid)['messages'][-1]
                self.assertEqual(newest['voice_metadata']['message_id'], saved_id)
                answer_request = {
                    'action': 'voice_answer',
                    'session_id': sid,
                    'message_id': saved_id,
                }

                inbound.append(dict(answer_request))
                await drain_socket()
                await finish_jobs()
                self.assertEqual(brain_inputs, ['Vâng anh hiểu rồi'])
                self.assertEqual(len(store.get_messages(sid)), 2)
                self.assertEqual(frames[-1]['utterance_id'], 'u1')

                inbound.append(dict(answer_request))
                await drain_socket()
                self.assertEqual(len(brain_inputs), 1)

                # The same utterance id with other words must not trigger a second action.
                inbound.append({**utterance, 'voice_text': 'Xóa mọi thứ'})
                await drain_socket()
                self.assertEqual(frames[-1]['type'], 'voice_commit_error')
                self.assertEqual(len(brain_inputs), 1)

                async def check_job_reserved_first(frame):
                    fresh_auto_receipt = (
                        frame['type'] == 'voice_receipt'
                        and frame.get('created')
                        and frame['response_policy'] == 'auto'
                    )
                    if fresh_auto_receipt:
                        self.assertIsNotNone(
                            runtime.get_job(sid),
                            'reserve session before awaiting socket receipt delivery',
                        )
                    frames.append(frame)

                namespace['send_client'] = check_job_reserved_first
                inbound.append(
                    {
                        **utterance,
                        'utterance_id': 'u2',
                        'voice_text': 'Mở chat',
                        'message': '[context] Mở chat',
                        'response_policy': 'auto',
                    }
                )
                await drain_socket()
                await finish_jobs()
                self.assertEqual(
                    brain_inputs[-1], '[context] Mở chat', 'brain keeps contextual instructions'
                )
                self.assertEqual(
                    store.get_messages(sid)[-1]['content'],
                    'Mở chat',
                    'history keeps immutable raw words',
                )
            finally:
                store._conn.close()


if __name__ == '__main__':
    unittest.main()
