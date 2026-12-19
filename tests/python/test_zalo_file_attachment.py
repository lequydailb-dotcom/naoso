"""Files sent to a personal Zalo bot: the real MCP message shape, who may trigger a download, and
network reads that stay inside their limits.

A file goes to the bot brain's inbox/khach, the same place every other bot channel uses. It travels
inside the private-chat batch (zc.gop_tin), and when its turn is dropped the downloaded copy is
deleted again.
"""

from _paths import ROOT, SERVER
import asyncio
import os
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='zalo-file-state-')
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import httpx
import zalo_attachments as za
import zalo_personal_channel as zc
from channels.zalo_personal import Transport

# What normalizeMessage() of naota-zalo 1.2.0 emits for a live message (history differs).
# Names, ids and the signed link are made up so the test can be public.
LIVE_FILE_MESSAGE = {
    'id': 'f1',
    'threadId': '1234567890',
    'threadType': 'dm',
    'senderId': '1234567890',
    'senderName': 'Example Sender',
    'type': 'share.file',
    'text': 'Sales report.xlsx',
    'timestamp': 1791830597925,
    'attachment': {
        'type': 'share.file',
        'url': 'https://files.zdn.vn/report?token=example',
        'description': 'Sales report.xlsx',
    },
    'replyTo': None,
}
PINNED_TARGET = ('files.zdn.vn', '93.184.216.34')
OVER_LIMIT = za.MAX_BYTES + 1


class TwoHalvesTooMany(httpx.AsyncByteStream):
    """A body with no length header whose two chunks together pass the size limit."""

    async def __aiter__(self):
        for _ in range(2):
            yield b'x' * (za.MAX_BYTES // 2 + 1)


def answers_ok(request):
    return httpx.Response(200, content=b'ok')


def mock_client_factory(handler):
    real_client = httpx.AsyncClient
    return lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs)


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = tempfile.TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name).resolve()
        self.inbox = self.root / 'brain' / 'inbox' / 'khach'

    def leftover_parts(self):
        return list(self.root.rglob('*.part'))

    async def fetch_with(self, handler, info=None):
        with (
            patch.object(za, 'public_target', AsyncMock(return_value=PINNED_TARGET)),
            patch.object(za.httpx, 'AsyncClient', mock_client_factory(handler)),
        ):
            return await za.fetch_file(info or za.normalize(LIVE_FILE_MESSAGE), self.inbox)

    def test_live_message_becomes_file_event(self):
        event = zc.chuan_hoa_tin({'id': 'a'}, LIVE_FILE_MESSAGE, {})
        self.assertEqual(event['message_type'], 'file')
        expected = {
            'url': LIVE_FILE_MESSAGE['attachment']['url'],
            'name': 'Sales report.xlsx',
            'size': None,
        }
        self.assertEqual(event['metadata']['attachment'], expected)

    def test_history_message_has_no_link_or_size(self):
        without_attachment = {k: v for k, v in LIVE_FILE_MESSAGE.items() if k != 'attachment'}
        info = za.normalize(without_attachment)
        self.assertEqual(info['url'], '')
        self.assertIsNone(info['size'])

    def test_size_field_spellings(self):
        for raw, size in [('123', 123), ('bad', None), (-1, 0)]:
            self.assertEqual(za.normalize({'attachment': {'size': raw}})['size'], size)
        content_style = {
            'content': {'href': 'https://files.zdn.vn/a', 'title': 'a.csv', 'fsize': 22}
        }
        self.assertEqual(za.normalize(content_style)['size'], 22)

    async def test_saved_over_pinned_ip_with_real_sni(self):
        def handler(request):
            self.assertEqual(request.url.host, '93.184.216.34')
            self.assertEqual(request.headers['host'], 'files.zdn.vn')
            self.assertEqual(request.extensions['sni_hostname'], 'files.zdn.vn')
            return httpx.Response(200, content=b'file bytes')

        saved, error = await self.fetch_with(handler)
        self.assertEqual(error, '')
        self.assertEqual(saved.read_bytes(), b'file bytes')
        self.assertEqual(saved.parent, self.inbox)
        self.assertTrue(saved.name.startswith('zalo_') and saved.name.endswith('Sales report.xlsx'))

    async def test_same_name_never_overwrites(self):
        paths = [(await self.fetch_with(answers_ok))[0] for _ in range(4)]
        self.assertEqual(len(set(paths)), 4)

    async def test_name_cannot_leave_inbox(self):
        sneaky = {'url': 'https://files.zdn.vn/a', 'name': '../../evil\\x.csv', 'size': 0}
        saved, _error = await self.fetch_with(answers_ok, sneaky)
        self.assertNotIn('..', saved.name)
        self.assertNotIn('\\', saved.name)
        self.assertEqual(saved.parent, self.inbox)

    async def test_http_errors_named(self):
        for status in (403, 404, 410, 500):
            saved, error = await self.fetch_with(lambda request: httpx.Response(status))
            self.assertIsNone(saved)
            self.assertIn(str(status), error)
        self.assertEqual(self.leftover_parts(), [])

    async def test_connect_error_hides_link(self):
        def handler(request):
            raise httpx.ConnectError('secret signed URL')

        saved, error = await self.fetch_with(handler)
        self.assertIsNone(saved)
        self.assertIn('ConnectError', error)
        self.assertNotIn('secret', error)

    async def test_no_link_blames_mcp(self):
        saved, error = await za.fetch_file({'name': 'a.xlsx'}, self.inbox)
        self.assertIsNone(saved)
        self.assertIn('MCP', error)

    async def test_too_big_by_metadata_header_or_stream(self):
        requests = []
        saved, _error = await self.fetch_with(
            lambda request: requests.append(request),
            {'url': 'https://files.zdn.vn/a', 'size': OVER_LIMIT},
        )
        self.assertIsNone(saved)
        self.assertFalse(requests)
        big_answers = (
            lambda request: httpx.Response(200, headers={'content-length': str(OVER_LIMIT)}),
            lambda request: httpx.Response(200, stream=TwoHalvesTooMany()),
        )
        for handler in big_answers:
            saved, error = await self.fetch_with(handler)
            self.assertIsNone(saved)
            self.assertIn('20MB', error)
        self.assertEqual(self.leftover_parts(), [])

    async def test_empty_body_and_redirect_loop(self):
        for handler in (
            lambda request: httpx.Response(200, content=b''),
            lambda request: httpx.Response(302, headers={'location': '/again'}),
        ):
            saved, error = await self.fetch_with(handler)
            self.assertIsNone(saved)
            self.assertTrue(error)

    async def test_private_addresses_refused(self):
        loop = asyncio.get_running_loop()
        for address in ('127.0.0.1', '10.1.1.1', '169.254.169.254', '::1', '192.168.1.2'):
            resolved = AsyncMock(return_value=[(2, 1, 6, '', (address, 443))])
            with patch.object(loop, 'getaddrinfo', resolved):
                with self.assertRaises(ValueError):
                    await za.public_target('https://files.zdn.vn/a')
        for url in (
            'http://files.zdn.vn/a',
            'https://127.0.0.1/a',
            'https://localhost/a',
            'https://u:p@files.zdn.vn/a',
            'https://files.zdn.vn:444/a',
        ):
            with self.assertRaises(ValueError):
                await za.public_target(url)

    async def test_redirect_target_checked_before_following(self):
        requests = []
        real_target = za.public_target

        async def target(url):
            if url == LIVE_FILE_MESSAGE['attachment']['url']:
                return PINNED_TARGET
            return await real_target(url)

        def handler(request):
            requests.append(request)
            return httpx.Response(302, headers={'location': 'https://127.0.0.1/private'})

        with (
            patch.object(za, 'public_target', target),
            patch.object(za.httpx, 'AsyncClient', mock_client_factory(handler)),
        ):
            saved, _error = await za.fetch_file(za.normalize(LIVE_FILE_MESSAGE), self.inbox)
        self.assertIsNone(saved)
        self.assertEqual(len(requests), 1)

    async def test_timeout_leaves_no_part_file(self):
        async def slow(request):
            await asyncio.sleep(0.1)
            return httpx.Response(200, content=b'ok')

        with patch.object(za, 'TIMEOUT', 0.01):
            saved, error = await self.fetch_with(slow)
        self.assertIsNone(saved)
        self.assertIn('TimeoutError', error)
        self.assertEqual(self.leftover_parts(), [])

    async def test_symlinked_inbox_refused(self):
        elsewhere = self.root / 'other'
        elsewhere.mkdir()
        self.inbox.parent.mkdir(parents=True)
        try:
            self.inbox.symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            self.skipTest('this machine cannot create symlinks')
        saved, _error = await self.fetch_with(answers_ok)
        self.assertIsNone(saved)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def write_sample(self, name, data):
        path = self.root / name
        if isinstance(data, str):
            path.write_text(data)
        else:
            path.write_bytes(data)
        return path

    def test_file_contents_for_the_turn(self):
        for ext in za.TEXT_EXTENSIONS:
            self.assertIn(
                'doanh thu 123', za.turn_text(self.write_sample('a' + ext, 'doanh thu 123'))
            )
        # PDF, Word and Excel are turned into text (turn_text with doc_text); a broken file says so.
        broken_sheet = za.turn_text(self.write_sample('a.xlsx', b'PK'))
        self.assertIn('không đọc được', broken_sheet)
        self.assertIn('Không suy đoán', broken_sheet)
        self.assertIn('chưa đọc nội dung', za.turn_text(self.write_sample('a.pptx', b'PK')))
        self.assertIn('Không đọc được', za.turn_text(self.write_sample('a.txt', b'\xff')))

    # ---- the transport decides whether a file is fetched at all ----

    def fresh_file_event(self):
        recent = dict(LIVE_FILE_MESSAGE, timestamp=time.time() * 1000)
        return zc.chuan_hoa_tin({'id': 'a'}, recent, {})

    async def run_turn(
        self,
        changes=None,
        pre=None,
        permission='auto',
        group=False,
        takeover='bot',
        reply_when='always',
        saved=None,
        ev=None,
        answer=None,
        swap_bot=False,
    ):
        event = ev or self.fresh_file_event()
        if group:
            event.update(chat_type='group', external_chat_id='g')
        event.update(changes or {})
        answer = answer or AsyncMock(return_value={'im_lang': True})
        transport = Transport(
            'a',
            [],
            answer,
            precheck_fn=AsyncMock(return_value=pre),
            download_dir=lambda chat: str(self.inbox),
            cfg_fn=lambda: {'muc_quyen': permission, 'reply_when': reply_when},
        )

        async def fake_fetch(*args):
            if swap_bot:
                zc._BOTS['a'] = object()  # the bot was switched off mid-download
            return (saved, '' if saved else 'link hết hạn')

        fetch = AsyncMock(side_effect=fake_fetch)
        with (
            patch.dict(zc._BOTS, {'a': transport}),
            patch.object(zc, 'ket_noi_theo_id', return_value={'id': 'a'}),
            patch.object(zc, 'chu_vua_nhan_tay', return_value=False),
            patch.object(zc, 'nhan_dien_goi', return_value=(False, False)),
            patch('conversations.che_do', return_value=takeover),
            patch.object(za, 'fetch_file', fetch),
        ):
            await transport.xu_ly(event)
        return fetch, answer

    def assert_untouched(self, fetch, answer):
        fetch.assert_not_awaited()
        answer.assert_not_awaited()

    def sample_csv(self, text='sku,total\nA,123'):
        return self.write_sample('report.csv', text)

    async def test_precheck_refusal_skips_download(self):
        self.assert_untouched(*await self.run_turn(pre={}))

    async def test_wrong_account_or_sender_skips_download(self):
        for changes in (
            {'account_id': 'wrong'},
            {'sender_type': 'human'},
            {'sender_id': ''},
            {'sender_id': 'stranger'},
        ):
            self.assert_untouched(*await self.run_turn(changes))

    async def test_read_only_permission_skips_download(self):
        for permission in ('suggest', 'read_docs'):
            self.assert_untouched(*await self.run_turn(permission=permission))

    async def test_failed_download_is_told_to_the_bot(self):
        fetch, answer = await self.run_turn()
        fetch.assert_awaited_once()
        answer.assert_awaited_once()
        self.assertIn('Không tải được file', answer.call_args.args[0])
        self.assertEqual(fetch.call_args.args[1], self.inbox)

    async def test_group_precheck_refusal_skips_download(self):
        self.assert_untouched(*await self.run_turn(pre={}, group=True))

    async def test_downloaded_file_reaches_the_bot(self):
        csv = self.sample_csv()
        fetch, answer = await self.run_turn(saved=csv)
        fetch.assert_awaited_once()
        prompt, meta = answer.call_args.args[:2]
        self.assertIn(str(csv), prompt)
        self.assertIn('A,123', prompt)
        self.assertEqual(meta['account_id'], 'a')

    async def test_human_takeover_skips_download(self):
        self.assert_untouched(*await self.run_turn(takeover='human'))

    async def test_untagged_group_message_skips_download(self):
        self.assert_untouched(*await self.run_turn(group=True, reply_when='auto'))

    async def test_allowed_group_downloads(self):
        fetch, answer = await self.run_turn(group=True)
        fetch.assert_awaited_once()
        answer.assert_awaited_once()

    async def test_real_precheck_refuses_audience_and_group(self):
        import chatbot_runtime
        import chatbot_store

        cases = [
            (
                {'audience': 'chon', 'people': ['owner']},
                {'chat_type': 'private', 'chat_id': 'stranger'},
            ),
            (
                {'groups': ['allowed'], 'reply_when': 'always'},
                {'chat_type': 'group', 'chat_id': 'blocked', 'user_id': 'u'},
            ),
        ]
        for settings, meta in cases:
            settings.update(id='test', muc_quyen='auto')
            with (
                patch.object(chatbot_store, 'get_bot', return_value=settings),
                patch.object(chatbot_runtime, '_ghi_nhom_cho'),
            ):
                self.assertIsNotNone(chatbot_runtime._make_precheck_fn('test')('file', meta))

    async def test_text_and_photo_need_no_download(self):
        for kind in ('text', 'image'):
            fetch, answer = await self.run_turn({'message_type': kind, 'text': 'xin chào'})
            fetch.assert_not_awaited()
            answer.assert_awaited_once()

    # ---- the private-chat batch (zc.gop_tin) keeps the files ----

    def batch_of(self, *parts):
        events = []
        for index, part in enumerate(parts):
            if part == 'file':
                event = self.fresh_file_event()
            else:
                event = dict(self.fresh_file_event(), message_type='text', text=part, metadata={})
            event['external_message_id'] = f'm{index}'
            events.append(event)
        return zc.gop_tin(events)

    def test_batch_collects_attachments(self):
        mixed = self.batch_of('xem giúp em', 'file')
        self.assertEqual(mixed['message_type'], 'text')
        self.assertEqual(mixed['text'], 'xem giúp em')
        names = [item['name'] for item in mixed['metadata']['attachments']]
        self.assertEqual(names, ['Sales report.xlsx'])
        self.assertNotIn('attachment', mixed['metadata'])
        files_only = self.batch_of('file', 'file')
        self.assertEqual(files_only['message_type'], 'file')
        self.assertEqual(len(files_only['metadata']['attachments']), 2)
        crowded = zc.gop_tin([self.fresh_file_event() for _ in range(zc.MAX_FILE_GOP + 3)])
        self.assertEqual(len(crowded['metadata']['attachments']), zc.MAX_FILE_GOP)
        self.assertNotIn('attachments', self.batch_of('chào', 'hỏi')['metadata'])

    async def test_batched_text_with_file_reaches_the_bot(self):
        csv = self.sample_csv()
        fetch, answer = await self.run_turn(
            ev=self.batch_of('xem giúp em file này', 'file'), saved=csv
        )
        fetch.assert_awaited_once()
        answer.assert_awaited_once()
        prompt = answer.call_args.args[0]
        self.assertIn('xem giúp em file này', prompt)
        self.assertIn('A,123', prompt)

    async def test_batched_file_alone_reaches_the_bot(self):
        csv = self.sample_csv('x')
        fetch, answer = await self.run_turn(ev=self.batch_of('file'), saved=csv)
        self.assertEqual(fetch.await_count, 1)
        answer.assert_awaited_once()
        self.assertIn('(người dùng gửi file)', answer.call_args.args[0])

    async def test_read_only_bot_answers_the_text_part(self):
        fetch, answer = await self.run_turn(
            ev=self.batch_of('lớp 9 còn chỗ không ạ', 'file'), permission='suggest'
        )
        fetch.assert_not_awaited()
        answer.assert_awaited_once()
        prompt = answer.call_args.args[0]
        self.assertIn('lớp 9 còn chỗ không ạ', prompt)
        self.assertIn('không có quyền lưu file', prompt)

    async def test_stranger_batch_drops_file_keeps_text(self):
        fetch, answer = await self.run_turn(
            ev=self.batch_of('chào', 'file'), changes={'sender_id': 'stranger'}
        )
        answer.assert_awaited_once()  # the words still get answered
        fetch.assert_not_awaited()

    async def test_dropped_turn_deletes_its_file(self):
        downloaded = self.write_sample('zalo_x_report.csv', 'x')
        fetch, answer = await self.run_turn(saved=downloaded, swap_bot=True)
        fetch.assert_awaited_once()
        answer.assert_not_awaited()
        self.assertFalse(downloaded.exists())
        downloaded.write_text('x')
        engine_down = AsyncMock(side_effect=RuntimeError('engine down'))
        await self.run_turn(
            saved=downloaded, answer=engine_down
        )  # xu_ly logs the failure, no raise
        engine_down.assert_awaited_once()
        self.assertFalse(downloaded.exists())


if __name__ == '__main__':
    unittest.main()
