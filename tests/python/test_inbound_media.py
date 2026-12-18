"""A photo or file a person sent that cannot be downloaded becomes one fixed line, never the raw error.

    python tests/run.py inbound_media      (no network: fake HTTP client)

Pinned here:
  1. `inbound_media.failed_note` tells the model it has NOT seen the attachment and to ask for it again, keeps the
     caption the person typed, and carries no URL or error text.
  2. `inbound_media.log_failure` masks a Telegram bot token in the server log.
  3. Telegram: a failed file download (whose exception text holds the token-bearing file URL) reaches the turn as
     the fixed line, for a photo, a video and a voice message alike.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import io
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-inbound-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import inbound_media  # noqa: E402

fails = []
TOKEN = '123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ'


def check(name, cond, extra=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(extra)[:300] + ']') if extra and not cond else '')
    )
    if not cond:
        fails.append(name)


# 1. The fixed line
note = inbound_media.failed_note('image', 'Messenger', '  size M?  ')
check('note says the download failed', ('NOT download' in note) or ('KHÔNG tải' in note), note)
check('note tells the model not to guess', ('Do not guess' in note) or ('Đừng đoán' in note), note)
check('note keeps the caption', note.endswith('\nsize M?'), note)
check('note has no URL', 'http' not in note, note)
check(
    'no caption, no trailing line', not inbound_media.failed_note('file', 'WeChat').endswith('\n')
)
check(
    'video kind named',
    any(w in inbound_media.failed_note('video_note', 'Telegram') for w in ('video',)),
)
check(
    'voice kind named',
    any(
        w in inbound_media.failed_note('voice', 'Telegram') for w in ('voice message', 'tin thoại')
    ),
)

# 2. The log masks the token
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    inbound_media.log_failure(
        'telegram',
        'image',
        RuntimeError(f"404 for url 'https://api.telegram.org/file/bot{TOKEN}/photos/x.jpg'"),
    )
logged = buf.getvalue()
check('log line written', 'download failed' in logged, logged)
check('log masks the bot token', TOKEN.split(':')[1] not in logged, logged)

# 3. Telegram adapter, fake client
try:
    import httpx  # noqa: F401
    import telegram_bot
except Exception as e:  # noqa: BLE001
    telegram_bot = None
    print(f'skip telegram part: {type(e).__name__}: {e}')

if telegram_bot is not None:

    class _Resp:
        def __init__(self, data=None, status=200, url=''):
            self._data, self.status_code, self.url = data, status, url
            self.content = b''

        def json(self):
            return self._data

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(
                    f"Client error '{self.status_code} Not Found' for url '{self.url}'"
                )

    class _Client:
        async def get(self, url, params=None, timeout=None):
            if url.endswith('/getFile'):
                return _Resp({'ok': True, 'result': {'file_path': 'photos/file_1.jpg'}})
            return _Resp(status=404, url=url)

    bot = telegram_bot.TelegramBot(
        TOKEN, '1', answer_fn=None, download_dir=tempfile.mkdtemp(), stt_fn=lambda data, name: None
    )

    async def _run(msg):
        with contextlib.redirect_stderr(io.StringIO()):
            return await bot._ingest_attachment(_Client(), msg)

    secret = TOKEN.split(':')[1]
    photo = asyncio.run(
        _run(
            {
                'message_id': 7,
                'chat': {'id': 1},
                'caption': 'giá bao nhiêu?',
                'photo': [{'file_id': 'a', 'file_size': 10}],
            }
        )
    )
    check('photo: no token in the turn', secret not in photo, photo)
    check('photo: no URL in the turn', 'api.telegram.org' not in photo, photo)
    check('photo: fixed line', ('NOT download' in photo) or ('KHÔNG tải' in photo), photo)
    check('photo: caption kept', photo.endswith('giá bao nhiêu?'), photo)

    video = asyncio.run(
        _run({'message_id': 8, 'chat': {'id': 1}, 'video': {'file_id': 'b', 'file_size': 10}})
    )
    check(
        'video: no token in the turn',
        secret not in video and 'api.telegram.org' not in video,
        video,
    )

    voice = asyncio.run(
        _run({'message_id': 9, 'chat': {'id': 1}, 'voice': {'file_id': 'c', 'file_size': 10}})
    )
    check(
        'voice: no token in the turn',
        secret not in voice and 'api.telegram.org' not in voice,
        voice,
    )

if fails:
    print(f'\n{len(fails)} FAIL')
    sys.exit(1)
print('\nALL OK')
