"""Hanging up a Live call does not throw away work the main brain is still doing. Offline.

    python tests/run.py voice_live_hangup

A user asked Naota to keep checking, hung up, and never got the answer: closing the socket made the
route cancel every handoff in flight. What this file pins down:
  - a handoff still running at hang-up is kept (it joins the chat's voice background work) and
    runs to the end;
  - its answer goes to the call's chat (`_voice_after_call`), never to the closed socket or the
    closed provider, and a "nothing new" follow-up posts nothing;
  - a file pasted during the call that is still being read is kept the same way;
  - the call's other tasks (the long-job heartbeat) still stop;
  - the voice background time limit stops a kept handoff and says so, as does stopping the
    background work by hand;
  - `_voice_after_call` posts through `_notify_owner` to `web:<sid>` with a job card, without
    pronouns or long dashes;
  - a new call in the same chat is not queued behind a handoff left running (the shared circuit of
    `_voice_ask_naota`).
"""

from _paths import ROOT, SERVER  # noqa: F401
import ast
import asyncio
import os
import re
import sys
import types
import unittest
import uuid

import voice_live
from _live_route import LiveRouteMixin

FAST_HEARTBEAT = {'STATUS_FIRST_S': 0.0, 'STATUS_EVERY_S': 0.0, 'STATUS_TICK_S': 0.01}
PRONOUNS = re.compile(r'\b(anh|em|mình|bạn|chị)\b')


def _session_id(frames):
    return next(f for f in frames if f['type'] == 'ready')['session_id']


def ask_naota(call_id, request):
    """The model's tool call handing `request` to the main brain."""
    return {'type': 'tool_call', 'id': call_id, 'name': 'ask_naota', 'args': {'request': request}}


def load_main_function(name, **namespace):
    """Compile one top-level function of main.py into `namespace` and return it."""
    tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
    node = next(
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    )
    exec(compile(ast.Module(body=[node], type_ignores=[]), name, 'exec'), namespace)
    return namespace[name]


class HangUpRouteTests(LiveRouteMixin, unittest.IsolatedAsyncioTestCase):
    async def _hang_up(self, harness):
        await harness.inbox.put({'type': 'stop'})
        await asyncio.wait_for(asyncio.shield(harness.route), 5)

    async def start_one_job(self, prov, harness, request):
        await prov.q.put(ask_naota('c1', request))
        await harness.until(lambda: len(harness.asks) == 1, 'the brain runs')

    async def test_running_handoff_finishes_and_posts_to_the_chat(self):
        snapshot = {}

        async def script(prov, harness):
            await self.start_one_job(prov, harness, 'kiểm tra doanh thu tuần này')
            await self._hang_up(harness)
            snapshot['frames'] = len(harness.frames)
            self.assertEqual(
                len(harness.kept), 1, "the running handoff joins the chat's background work"
            )
            self.assertEqual(harness.after_call, [], 'nothing posted before the brain answers')
            harness.release(0)
            await harness.until(lambda: harness.after_call, 'the answer is posted after the call')
            snapshot['after'] = list(harness.after_call)
            snapshot['late'] = list(harness.late_sends)

        prov, frames, _asks, saved = await self.run_route(script, ['Doanh thu tuần này 120 triệu.'])
        session_id = _session_id(frames)
        self.assertEqual(
            snapshot['after'],
            [(session_id, 'kiểm tra doanh thu tuần này', 'Doanh thu tuần này 120 triệu.', 'done')],
        )
        self.assertEqual(len(frames), snapshot['frames'], 'the closed socket gets nothing more')
        self.assertEqual(snapshot['late'], [])
        self.assertEqual(prov.results, [], 'the closed provider gets no tool result')
        self.assertEqual(prov.after_close, [])
        self.assertFalse(any(f['type'] == 'tool_result' for f in frames))
        self.assertFalse(
            any('120 triệu' in m['content'] for m in saved),
            'the route does not save it: the chat delivery does, exactly once',
        )

    async def test_pasted_file_still_being_read_is_kept(self):
        pasted = {
            'type': 'ask',
            'text': '[File đính kèm]\n\nxem ảnh này',
            'display': 'xem ảnh này',
            'files': ['a.png'],
        }

        async def script(prov, harness):
            await harness.inbox.put(pasted)
            await harness.until(lambda: len(harness.asks) == 1, 'the brain reads the file')
            await self._hang_up(harness)
            harness.release(0)
            await harness.until(lambda: harness.after_call, 'the answer is posted after the call')

        prov, _frames, _asks, _saved = await self.run_route(script, ['Ảnh là một bát mì.'])
        self.assertEqual(self.posted_items(), [('xem ảnh này', 'Ảnh là một bát mì.', 'done')])
        self.assertEqual(prov.readbacks, [])
        self.assertEqual(prov.after_close, [])

    async def test_heartbeat_still_stops_at_hang_up(self):
        async def script(prov, harness):
            await prov.q.put(ask_naota('c1', 'báo cáo dài'))
            await harness.until(
                lambda: prov.status_calls, 'the long-job heartbeat speaks during the call'
            )
            await self._hang_up(harness)
            await asyncio.sleep(0.1)  # long enough for several heartbeat ticks
            harness.release(0)
            await harness.until(lambda: harness.after_call, 'the answer is posted after the call')

        prov, _frames, _asks, _saved = await self.run_route(
            script, ['xong'], live_overrides=FAST_HEARTBEAT
        )
        self.assertEqual(prov.after_close, [], 'the heartbeat does not talk to the closed provider')

    async def test_time_limit_stops_a_kept_handoff_and_says_so(self):
        async def script(prov, harness):
            await self.start_one_job(prov, harness, 'quét kho')
            await self._hang_up(harness)
            await harness.until(lambda: harness.after_call, 'the time limit posts a line')

        await self.run_route(script, ['never'], after_call_limit=0.05)
        self.assertEqual(self.posted_items(), [('quét kho', '', 'timeout')])

    async def test_stopping_the_background_work_cancels_it_and_says_so(self):
        async def script(prov, harness):
            await self.start_one_job(prov, harness, 'quét kho')
            await self._hang_up(harness)
            harness.kept[0].cancel()  # what huy_viec_nen_giong does for "stop the background work"
            await harness.until(lambda: harness.after_call, 'the stop is posted')

        await self.run_route(script, ['never'])
        self.assertEqual(self.posted_items(), [('quét kho', '', 'cancelled')])

    async def test_nothing_new_follow_up_posts_nothing(self):
        async def script(prov, harness):
            await prov.q.put(ask_naota('c1', 'tra đơn hàng'))
            await harness.until(lambda: len(harness.asks) == 1, 'the first job runs')
            await prov.q.put(ask_naota('c2', 'nhớ kèm cả đơn hôm qua'))
            await harness.until(lambda: len(harness.asks) == 2, 'the follow-up runs in parallel')
            await self._hang_up(harness)
            self.assertEqual(len(harness.kept), 2)
            harness.release(1)
            harness.release(0)
            await harness.until(lambda: harness.after_call, 'the real answer is posted')
            await asyncio.sleep(0.05)

        await self.run_route(script, ['3 đơn mới.', voice_live.FOLLOWUP_NOOP])
        self.assertEqual(self.posted_items(), [('tra đơn hàng', '3 đơn mới.', 'done')])

    async def test_answer_given_during_the_call_is_not_posted_again(self):
        async def script(prov, harness):
            await self.start_one_job(prov, harness, 'tra đơn')
            harness.release(0)
            await harness.until(
                lambda: prov.results, 'the answer reaches the model during the call'
            )
            await self._hang_up(harness)
            self.assertEqual(harness.kept, [])

        await self.run_route(script, ['3 đơn.'])
        self.assertEqual(self.posted_items(), [])

    async def run_route(self, script, answers, **kw):
        """Like the mixin's, but also exposes the after-call posts as `self.posted`:
        [(session id, request, answer, status)]."""
        self.posted = []

        async def run_script_recording_posts(prov, harness):
            self.posted = harness.after_call
            await script(prov, harness)

        return await super().run_route(run_script_recording_posts, answers, **kw)

    def posted_items(self):
        return [(request, answer, status) for _sid, request, answer, status in self.posted]


class AfterCallDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def _deliver(self, lang='vi'):
        notifications = []

        async def record_notify(owner_chat, text, **kw):
            notifications.append((owner_chat, text, kw))
            return True, ''

        deliver = load_main_function(
            '_voice_after_call',
            _notify_owner=record_notify,
            WEB_CHAT_PREFIX='web:',
            VOICE_BG_TIMEOUT=600.0,
            sys=sys,
            localefmt=types.SimpleNamespace(chu=lambda vi, en: vi if lang == 'vi' else en),
        )
        return deliver, notifications

    async def test_answer_goes_to_the_calls_chat_with_a_job_card(self):
        deliver, notifications = self._deliver()
        self.assertTrue(await deliver('S1', 'brain', 'kiểm tra doanh thu', '120 triệu.'))
        owner, text, options = notifications[0]
        self.assertEqual(owner, 'web:S1')
        self.assertEqual(text, '120 triệu.')
        self.assertEqual(
            options['viec'], {'kind': 'job', 'status': 'done', 'title': 'kiểm tra doanh thu'}
        )
        self.assertEqual(options['kind'], 'answer')
        self.assertEqual(options['brain'], 'brain')

    async def test_empty_answer_or_chat_posts_nothing(self):
        deliver, notifications = self._deliver()
        self.assertFalse(await deliver('S1', 'brain', 'x', '  '))
        self.assertFalse(await deliver('', 'brain', 'x', 'answer'))
        self.assertEqual(notifications, [])

    async def test_stopped_work_says_so_without_pronouns_or_long_dashes(self):
        for lang in ('vi', 'en'):
            deliver, notifications = self._deliver(lang)
            await deliver('S1', 'brain', 'quét kho', '', status='timeout')
            await deliver('S1', 'brain', 'quét kho', '', status='cancelled')
            self.assertEqual(
                [options['viec']['status'] for _owner, _text, options in notifications],
                ['timeout', 'cancelled'],
            )
            self.assertIn('10', notifications[0][1], 'the time limit is given in minutes')
            for _owner, text, _options in notifications:
                self.assertTrue(text)
                self.assertNotIn('\u2014', text)
                self.assertNotIn('\u2013', text)
                if lang == 'vi':
                    self.assertIsNone(PRONOUNS.search(text.lower()), text)


class SharedCircuitTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_new_call_does_not_queue_behind_a_kept_handoff(self):
        session_keys = []
        gates = {}

        def gate(request):
            return gates.setdefault(request, asyncio.Event())

        async def fake_tg_answer(request, meta=None, **kw):
            session_keys.append(meta['chat_id'])
            await gate(request).wait()
            return {'text': request + ' ok'}

        shared_runs = {}
        ask = load_main_function(
            '_voice_ask_naota',
            _VOICE_SHARED_RUNS=shared_runs,
            uuid=uuid,
            os=os,
            _TG_SESS={},
            _voice_agent=lambda s, b: None,
            _tg_session=lambda k: {},
            _agent_sess_key=lambda k, a: k,
            _brain_root=lambda b: '/nonexistent-brain',
            _tg_answer=fake_tg_answer,
            channel_context=types.SimpleNamespace(strip_control_blocks=lambda t: t),
        )
        # A handoff kept alive after the previous call ended.
        leftover = asyncio.ensure_future(ask('old', 'S1', 'brain'))
        await asyncio.sleep(0)
        self.assertEqual(session_keys, ['voice:S1'])
        self.assertEqual(shared_runs, {'S1': 1})
        # The next call's first handoff.
        fresh = asyncio.ensure_future(ask('new', 'S1', 'brain'))
        await asyncio.sleep(0)
        self.assertRegex(
            session_keys[1],
            r'^voice:S1:[0-9a-f]{8}$',
            'a one-off circuit, not a queue behind the old one',
        )
        gate('new').set()
        self.assertEqual(await fresh, 'new ok')
        gate('old').set()
        self.assertEqual(await leftover, 'old ok')
        self.assertEqual(shared_runs, {}, 'the counter clears once the shared circuit is free')
        gate('again').set()
        await ask('again', 'S1', 'brain')
        self.assertEqual(session_keys[2], 'voice:S1', 'a free chat goes back to its shared circuit')
        gate('own').set()
        await ask('own', 'S1', 'brain', key='voice:S1:p2')
        self.assertEqual(session_keys[3], 'voice:S1:p2')
        self.assertEqual(shared_runs, {}, 'a run on its own circuit leaves the counter alone')


if __name__ == '__main__':
    unittest.main()
