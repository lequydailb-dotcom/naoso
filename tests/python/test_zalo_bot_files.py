"""A file sent to a Zalo Bot is read, or the sender hears that it did not arrive (never silence).

    python tests/run.py zalo_bot_files      (no network: the download is faked, the bot is real)

Owner report 2026-11-12: "the Zalo chatbot only receives text, not files". The gateway knew text,
photos, stickers and voice messages; any other event returned None and the message vanished
without a word. Zalo documents no file event: a PDF, a spreadsheet or a video shows up as
`message.unsupported.received`, and nobody has published what that event carries.
What is guarded here:
  1. `find_file` finds a link under every name a file could travel under, while a bare `url`
     is not mistaken for a file;
  2. a file with a link lands in the brain inbox and its text reaches the turn (PDF, Word,
     Excel, plain text), a photo sent as a file takes the photo route, and a file without an
     extension gets its name from its first bytes;
  3. a message without a link still starts a turn, on a note that the content never arrived;
  4. the owner's bot downloads nothing for a chat that is not allowed yet;
  5. the receive loop runs the turn for an unsupported message, and keeps a file whose caption
     came as `text`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import io
import tempfile
import zipfile
from pathlib import Path

import conversations
import vision_input
import zalo_attachments
import zalo_bot as zb

fails = []


def check(name, cond, extra=''):
    shown = '  [' + str(extra)[:300] + ']' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


WORK_DIR = Path(tempfile.mkdtemp(prefix='zalo-bot-files-'))
INBOX = WORK_DIR / 'inbox' / 'zalo'
NO_CONTENT_NOTE = 'KHÔNG chuyển nội dung'


def new_bot(**options):
    options.setdefault('answer_fn', None)
    answer_fn = options.pop('answer_fn')
    return zb.ZaloBot('123:abc', '', answer_fn, download_dir=str(INBOX), **options)


class ForbiddenClient:
    """Stands in for the gateway's HTTP client. Files travel through
    `zalo_attachments.fetch_file`, so any request made here is a bug."""

    def __init__(self):
        self.calls = []

    async def get(self, url, timeout=None):
        self.calls.append(url)
        raise AssertionError('the gateway client must not be used for a file')


download_requests = []


@contextlib.contextmanager
def downloads_return(content=b'', failure=''):
    """Swap `fetch_file` for one that writes `content` into the inbox, or reports `failure`."""

    async def fetch(info, inbox, max_bytes=0):
        download_requests.append(info)
        if failure:
            return None, failure
        folder = Path(inbox)
        folder.mkdir(parents=True, exist_ok=True)
        saved_name = zalo_attachments.safe_name(info.get('name') or 'file')
        saved = folder / ('zalo_%02d_' % len(download_requests) + saved_name)
        saved.write_bytes(content)
        return saved, ''

    original = zalo_attachments.fetch_file
    zalo_attachments.fetch_file = fetch
    try:
        yield
    finally:
        zalo_attachments.fetch_file = original


def ingest(gateway, event, message, content=b'', failure=''):
    with downloads_return(content, failure):
        return asyncio.run(gateway._ingest_attachment(ForbiddenClient(), event, message))


def incoming(**fields):
    message = {
        'message_id': 'm1',
        'chat': {'id': 'c1', 'chat_type': 'PRIVATE'},
        'from': {'id': 'c1', 'display_name': 'Ted', 'is_bot': False},
    }
    message.update(fields)
    return message


def word_document(sentence):
    """The bytes of a minimal .docx whose single paragraph is `sentence`."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr(
            'word/document.xml',
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>' + sentence + '</w:t></w:r></w:p></w:body></w:document>',
        )
    return buffer.getvalue()


# ---- 1. find_file: the payload shape is unpublished, so several spellings are accepted ----


def find_file_checks():
    find = zb.find_file
    check(
        'flat link and name',
        find({'file_url': 'https://f.zalo/x?t=1', 'file_name': 'Bao gia.pdf', 'file_size': 2048})
        == {'url': 'https://f.zalo/x?t=1', 'name': 'Bao gia.pdf', 'size': 2048},
    )
    check(
        'nested object',
        find({'document': {'url': 'https://f.zalo/a', 'name': 'a.docx', 'size': '10'}})
        == {'url': 'https://f.zalo/a', 'name': 'a.docx', 'size': 10},
    )
    first_of_list = find({'attachments': [{'href': 'https://f.zalo/b.xlsx'}]})
    check('list of attachments: the first one', first_of_list['url'] == 'https://f.zalo/b.xlsx')
    check(
        'no name in the payload: the last part of the link',
        find({'video_url': 'https://f.zalo/v/clip%201.mp4?x=1'})['name'] == 'clip 1.mp4',
    )
    check("no name anywhere: 'file'", find({'file_url': 'https://f.zalo/'})['name'] == 'file')
    check('no link: empty', find(incoming()) == {} and find(None) == {})
    check(
        'a bare `url` is not a file (it may be a shared web link)',
        find({'url': 'https://vnexpress.net/'}) == {},
    )
    check(
        'a photo field is not a file (photos keep their own path)',
        find({'photo_url': 'https://f.zalo/p.jpg'}) == {},
    )


# ---- 2. A file that comes with a link is downloaded and read ----


def linked_file_checks():
    price_list = incoming(
        file_url='https://f.zalo/x', file_name='gia.csv', caption='xem giúp bảng giá'
    )
    turn = ingest(new_bot(), zb.SK_UNSUPPORTED, price_list, 'ten,gia\nnuoc mam,45000\n'.encode())
    check('a text file: its content reaches the turn', 'nuoc mam,45000' in turn, turn)
    check(
        'the gateway marker carries the saved path inside the inbox',
        'gateway đã tải về: ' + str(INBOX) in turn and 'gia.csv' in turn,
        turn,
    )
    check(
        "the caption stays the sender's words, after the file",
        turn.rstrip().endswith('xem giúp bảng giá'),
        turn[-80:],
    )
    request = download_requests[-1]
    check(
        'the download gets the link, name and size',
        request['url'] == 'https://f.zalo/x' and request['name'] == 'gia.csv',
    )
    check('the inbox shows it as a file', conversations.loai_tin_tu_chu(turn) == 'file')

    note_file = incoming(file={'url': 'https://f.zalo/y', 'file_name': 'ghi chu.txt'})
    turn = ingest(new_bot(), 'message.file.received', note_file, b'hello')
    check('an event name Zalo has not documented yet is read the same way', '"hello"' in turn, turn)

    turn = ingest(
        new_bot(),
        zb.SK_UNSUPPORTED,
        incoming(file_url='https://f.zalo/d/8f3a'),
        word_document('Hop dong thue nha'),
    )
    check(
        'a Word file without an extension is named from its content and read',
        'Hop dong thue nha' in turn and '.docx]' in turn.split('\n', 1)[0],
        turn[:300],
    )

    png_bytes = b'\x89PNG\r\n\x1a\n' + b'0' * 32
    turn = ingest(
        new_bot(), zb.SK_UNSUPPORTED, incoming(file_url='https://f.zalo/d/9c1b'), png_bytes
    )
    remaining_text, images = vision_input.take_image_markers(turn, WORK_DIR)
    check(
        'a photo sent as a file goes the photo way (the bot can look at it)',
        len(images) == 1 and images[0].endswith('.png') and 'đã tải về' not in remaining_text,
        turn,
    )

    turn = ingest(
        new_bot(),
        zb.SK_UNSUPPORTED,
        incoming(file_url='https://f.zalo/z.pdf'),
        failure='file lớn hơn 20MB nên không tải',
    )
    check(
        'a failed download says why and forbids a guess',
        'không tải về được' in turn and '20MB' in turn and 'không đoán' in turn.lower(),
        turn,
    )


# ---- 3. A payload without a link: the turn still runs, on an honest note ----


def missing_link_checks():
    gateway = new_bot()
    requests_before = len(download_requests)
    turn = ingest(gateway, zb.SK_UNSUPPORTED, incoming())
    check(
        'no link: the sender is told the content did not reach the bot',
        NO_CONTENT_NOTE in turn and 'không nhận được' in turn,
        turn,
    )
    check('no link: nothing is downloaded', len(download_requests) == requests_before)
    check(
        'no link: warned on stderr once, not on every message',
        gateway._warned_no_file_link is True,
    )
    shown_as = conversations.loai_tin_tu_chu(turn)
    check('the inbox shows that note as a file, not as a photo', shown_as == 'file', shown_as)
    check(
        'an unknown event without a link gets the same note',
        NO_CONTENT_NOTE in ingest(new_bot(), 'message.location.received', incoming()),
    )
    check(
        'a text event without text is still nothing',
        ingest(new_bot(), zb.SK_TEXT, incoming()) is None,
    )
    check(
        'a sticker keeps its own line',
        'sticker' in ingest(new_bot(), zb.SK_STICKER, incoming()).lower(),
    )


# ---- 4. The owner's bot fetches nothing for a chat that is not allowed yet ----


def allow_list_checks():
    requests_before = len(download_requests)
    gated = new_bot(download_ok_fn=lambda chat: chat == 'allowed', stt_fn=None)
    client = ForbiddenClient()
    everything = incoming(
        file_url='https://f.zalo/x.pdf',
        photo_url='https://f.zalo/p.jpg',
        voice_url='https://f.zalo/v.aac',
    )
    with downloads_return(b'x'):
        turns = [
            asyncio.run(gated._ingest_attachment(client, event, everything))
            for event in (zb.SK_UNSUPPORTED, zb.SK_ANH, zb.SK_VOICE)
        ]
    check(
        'a chat not allowed yet: no file, photo or voice message is fetched',
        len(download_requests) == requests_before and not client.calls,
        turns,
    )
    check(
        '...and the turn still gets a line, so the precheck can answer with the pairing code',
        all(turn and 'chưa được cho phép' in turn for turn in turns),
        turns,
    )
    turn = ingest(
        new_bot(download_ok_fn=lambda chat: chat == 'c1'),
        zb.SK_UNSUPPORTED,
        incoming(file_url='https://f.zalo/x', file_name='a.txt'),
        b'ok',
    )
    check('an allowed chat is downloaded as usual', '"ok"' in turn, turn)
    main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
    check(
        "main.py hands the owner's allow-list to the gateway",
        'download_ok_fn=_zalo_download_ok' in main_source,
    )


# ---- 5. The receive loop: an unsupported message gets a turn, a caption in `text` hides no file ----


class ScriptedLoopBot(zb.ZaloBot):
    """The real receive loop on a script of update rounds; `_dispatch` only notes each turn."""

    def __init__(self, rounds):
        super().__init__('123:abc', '', None, download_dir=str(INBOX))
        self.rounds = list(rounds)
        self.turns = []

    async def _api(self, client, method, **payload):
        if method == 'getMe':
            return {'ok': True, 'result': {'id': 'bot1', 'account_name': 'bot.x'}}
        if method != 'getUpdates' or payload.get('timeout') == 1:
            return {'ok': True, 'result': []}
        if self.rounds:
            return {'ok': True, 'result': self.rounds.pop(0)}
        self._stop = True
        return {'ok': True, 'result': []}

    async def _dispatch(self, client, chat, text, meta=None):
        self.turns.append((chat, text))


def receive_loop_checks():
    captioned_file = incoming(
        message_id='u2', text='báo giá tháng 11', file_url='https://f.zalo/q', file_name='q.txt'
    )
    looping = ScriptedLoopBot(
        [
            {'event_name': zb.SK_UNSUPPORTED, 'message': incoming(message_id='u1')},
            {'event_name': 'message.file.received', 'message': captioned_file},
            {
                'event_name': zb.SK_UNSUPPORTED,
                'message': incoming(message_id='u3', text='chào shop'),
            },
        ]
    )
    with downloads_return(b'gia 45000'):
        asyncio.run(looping._loop())
    turns = looping.turns
    check(
        'loop: three messages, three turns (the unsupported one is no longer dropped)',
        len(turns) == 3,
        turns,
    )
    check(
        'loop: the unsupported message starts a turn on the honest note',
        turns and NO_CONTENT_NOTE in turns[0][1],
        turns[:1],
    )
    check(
        'loop: a file whose caption came as `text` is still read, caption kept',
        len(turns) > 1
        and 'gia 45000' in turns[1][1]
        and turns[1][1].rstrip().endswith('báo giá tháng 11'),
        turns[1:2],
    )
    check(
        'loop: an unsupported message that carries text is a plain text turn',
        len(turns) > 2 and turns[2][1] == 'chào shop',
        turns[2:3],
    )


find_file_checks()
linked_file_checks()
missing_link_checks()
allow_list_checks()
receive_loop_checks()

print()
if fails:
    print(f'{len(fails)} FAILED:', *fails, sep='\n  ')
    raise SystemExit(1)
print('all passed')
