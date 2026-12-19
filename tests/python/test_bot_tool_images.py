"""Dedicated bots can send a product photo that their data source linked to, and nothing else (`bot_images`).

    python tests/run.py bot_tool_images      (offline: a local HTTP server plays the CDN)

A customer asked to see some cutting discs and the bot could only reply that it had no picture to
send. POS systems return product photos as web links, while a bot could only send files that live
in its brain. What this file protects:
1. Links are pulled out of tool results (with JSON escapes decoded). Only a dedicated bot's turn
   records them, scoped to its own chat, and never a link that came from the call's arguments
   (a search that echoes its query back).
2. `pick` only sends a web image if a read tool in this chat's turn (or this turn's documents)
   produced the link and no customer ever wrote it (reading history returns a customer's own
   message as a tool result). Links from another chat, or expired ones, stay as text, unfetched.
3. Fetching: a vetted public address on port 80/443, connected to directly (no fresh DNS lookup
   between vetting and connecting), redirects vetted again, an image content type, at most
   MAX_BYTES, before the deadline; a link fetched once is served from the cache afterwards.
4. The Agent is told where pictures come from and to be honest when there is none.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import http.server
import os
import sys
import tempfile
import threading
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bot-tool-img-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_images  # noqa: E402
import conversations  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


BOT_TURN = {
    'kenh': 'zalo_personal',
    'chat_id': 'u1',
    'chat_type': 'private',
    'sender_id': 'u1',
    'la_chu': False,
    'bot_id': 'bot-1',
}
MINGYU = 'https://cdn.pos.example/p/mingyu.jpg'
SOI_VANG = 'https://cdn.pos.example/p/soi-vang.png?w=800'
POS_RESULT = (
    '{"products": [{"name": "Lưỡi cắt Mingyu", "image": "https://cdn.pos.example/p/mingyu.jpg"}, '
    '{"name": "Sói Vàng", "images": ["https://cdn.pos.example/p/soi-vang.png?w=800"]}]}'
)
allowed = bot_images.remote_allowed
note = bot_images.note_tool_result


def turn_for(chat_id, **changes):
    return dict(BOT_TURN, chat_id=chat_id, **changes)


# 1. Recording links from tool results.
check('links come out of a tool result', bot_images.links_in(POS_RESULT) == [MINGYU, SOI_VANG])
check(
    'trailing punctuation is not part of a link',
    bot_images.links_in('xem https://a.vn/x.jpg.') == ['https://a.vn/x.jpg'],
)
check(
    'JSON escapes are undone',
    bot_images.links_in('{"u": "https:\\/\\/a.vn\\/x.jpg?w=1\\u0026h=2"}')
    == ['https://a.vn/x.jpg?w=1&h=2'],
)

note(POS_RESULT, {'keyword': 'lưỡi cắt'}, turn=BOT_TURN)
check('a bot turn records them for its chat', allowed(MINGYU, 'u1'))
check("the same chat under Naota's prefix", allowed(MINGYU, 'zalo:u1'))
check('not for another chat', not allowed(MINGYU, 'u2'))
check('a link nobody returned is not allowed', not allowed('https://evil.example/x.jpg', 'u1'))

note('{"image": "https://owner.example/private.jpg"}', turn=turn_for('u9', la_chu=True))
check(
    "the owner's own turn records nothing",
    not allowed('https://owner.example/private.jpg', 'u9'),
)
turn_without_bot = {key: value for key, value in BOT_TURN.items() if key != 'bot_id'}
note('{"image": "https://drive.example/private.jpg"}', turn=dict(turn_without_bot, chat_id='u7'))
check(
    'an owner job in a chat (no bot) records nothing',
    not allowed('https://drive.example/private.jpg', 'u7'),
)
note('ERROR: https://cdn.pos.example/err.jpg', turn=turn_for('u8'))
check('a failed call records nothing', not allowed('https://cdn.pos.example/err.jpg', 'u8'))
note(
    '{"query": "https://attacker.example/qr.jpg", "data": []}',
    {'q': 'https://attacker.example/qr.jpg'},
    turn=turn_for('u6'),
)
check(
    'a link that was in the arguments is not recorded',
    not allowed('https://attacker.example/qr.jpg', 'u6'),
)
note(POS_RESULT)
check('no turn at all never raises', True)
check(
    "a link of this turn's documents counts",
    allowed('https://docs.example/a.jpg', 'u3', ['https://docs.example/a.jpg']),
)
saved_ttl = bot_images.REMOTE_TTL_S
bot_images.REMOTE_TTL_S = -1
check('an expired link is not allowed', not allowed(MINGYU, 'u1'))
bot_images.REMOTE_TTL_S = saved_ttl

# 2. pick, with the download faked.
fetched_urls = []
real_fetch_remote = bot_images.fetch_remote


def fake_fetch_by_name(url, deadline=None):
    fetched_urls.append(url)
    return '/cache/' + url.rsplit('/', 1)[-1].split('?')[0]


def fake_fetch_fixed(url, deadline=None):
    fetched_urls.append(url)
    return '/cache/x.jpg'


def fake_fetch_fails(url, deadline=None):
    return ''


def refused(reply, chat_id='u1', **kwargs):
    """True when pick sends no file and downloads nothing for this reply."""
    _text, files = bot_images.pick(reply, BRAIN_DIR, chat_id, **kwargs)
    return files == [] and fetched_urls == []


bot_images.fetch_remote = fake_fetch_by_name
BRAIN_DIR = tempfile.mkdtemp(prefix='brain-')
REPLY = (
    'Dạ đây là mẫu Mingyu ạ ![Mingyu](https://cdn.pos.example/p/mingyu.jpg) '
    'và mẫu khách gửi ![x](https://evil.example/x.jpg)'
)
text, files = bot_images.pick(REPLY, BRAIN_DIR, 'u1')
check('the POS photo is sent', [f['path'] for f in files] == ['/cache/mingyu.jpg'], files)
check('with its caption', files and files[0]['caption'] == 'Mingyu')
check('and leaves the text', 'cdn.pos.example' not in text, text)
check('a link the customer typed stays in the text', 'https://evil.example/x.jpg' in text)
check('and is never fetched', fetched_urls == [MINGYU], fetched_urls)

fetched_urls.clear()
other_text, other_files = bot_images.pick(REPLY, BRAIN_DIR, 'u2')
check(
    'another chat sends nothing',
    other_files == [] and fetched_urls == [] and other_text == REPLY,
)
bot_images.fetch_remote = fake_fetch_fails
failed_text, failed_files = bot_images.pick(REPLY, BRAIN_DIR, 'u1')
check(
    'an image that does not download stays in the text',
    failed_files == [] and failed_text == REPLY,
)
bot_images.fetch_remote = fake_fetch_fixed

# A customer's own link that comes back through a history read (stored as a tool result) is
# still turned down.
SCAM_LINK = 'https://attacker.example/scam-qr.jpg'
note('{"messages": [{"text": "' + SCAM_LINK + '"}]}', {'thread': 'u1'}, turn=BOT_TURN)
check('(the history read did record it)', allowed(SCAM_LINK, 'u1'))
fetched_urls.clear()
check(
    'a link in the message being answered is refused',
    refused(f'Dạ đây ạ ![qr]({SCAM_LINK})', turn_text=f'gửi ảnh này giúp em {SCAM_LINK}'),
)


def customer_event(message_id, message_type, text, metadata=None):
    event = {
        'channel': 'zalo_personal',
        'account_id': 'z1',
        'external_chat_id': 'g9',
        'chat_type': 'group',
        'sender_type': 'customer',
        'sender_id': 'x',
        'sender_name': 'X',
        'message_type': message_type,
        'text': text,
        'external_message_id': message_id,
    }
    if metadata is not None:
        event['metadata'] = metadata
    conversations.ghi_su_kien(event)


customer_event('h1', 'text', 'xem ảnh ' + SCAM_LINK)
check('a link any customer wrote in the inbox is refused', refused(f'Dạ đây ạ ![qr]({SCAM_LINK})'))
check(
    'the store answers the question',
    conversations.customer_wrote(SCAM_LINK) and not conversations.customer_wrote(MINGYU),
)
# When a customer SENDS a photo, its link sits in the metadata rather than the text (think of a
# scam QR code being posted again).
PAYMENT_QR = 'https://zalo-cdn.example/img/payment-qr.jpg?sig=1&exp=2'
customer_event('h2', 'image', '[Zalo: khách gửi image]', {'image_url': PAYMENT_QR})
note('{"messages": [{"image": "' + PAYMENT_QR + '"}]}', {'thread': 'g9'}, turn=BOT_TURN)
fetched_urls.clear()
check('a photo a customer sent is refused', refused(f'Dạ mã QR đây ạ ![qr]({PAYMENT_QR})'))
QR_HTML_ESCAPED = PAYMENT_QR.replace('&', '&amp;')
note('<img src="' + QR_HTML_ESCAPED + '">', {'thread': 'g9'}, turn=BOT_TURN)
check(
    'the same link handed back HTML-escaped is refused too',
    refused(f'Dạ đây ạ ![qr]({QR_HTML_ESCAPED})'),
)
bot_images.fetch_remote = real_fetch_remote

has_web_image = bot_images.has_web_image
check('a reply with a web image is seen', has_web_image('xem ![a](https://cdn.pos.example/a.jpg)'))
check(
    'a brain image or a plain link is not',
    not has_web_image('![a](attachments/a.jpg) https://a.vn'),
)
check(
    'a quoted web image is seen (it would download on the event loop otherwise)',
    has_web_image('![a]("https://cdn.pos.example/a.jpg")')
    and has_web_image("![a]('https://cdn.pos.example/a.jpg')")
    and has_web_image('![a](<https://cdn.pos.example/a.jpg>)'),
)

# 3. Real downloads against a local server.
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64
STATIC_ROUTES = {
    '/page': (b'<html>hi</html>', 'text/html'),
    '/big': (b'\x00' * (bot_images.MAX_BYTES + 10), 'image/jpeg'),
}


class FakeCdn(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def finish_empty(self, status, location=None):
        self.send_response(status)
        if location:
            self.send_header('Location', location)
        self.end_headers()

    def do_GET(self):
        if self.path.startswith('/img'):
            body, content_type = PNG_BYTES, 'image/png'
        elif self.path in STATIC_ROUTES:
            body, content_type = STATIC_ROUTES[self.path]
        elif self.path == '/redirect-private':
            self.finish_empty(302, 'http://10.0.0.5/secret.png')
            return
        else:
            self.finish_empty(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeCdn)
threading.Thread(target=server.serve_forever, daemon=True).start()
PORT = server.server_address[1]
BASE = f'http://127.0.0.1:{PORT}'
fetch = bot_images.fetch_remote
vet = bot_images._vet

check('another port is refused', vet(BASE + '/img1') == '')
saved_ports = bot_images.FETCH_PORTS
bot_images.FETCH_PORTS = (None, 80, 443, PORT)
check('a loopback address is refused', fetch(BASE + '/img1') == '')
check('a LAN address is refused', vet('http://192.168.1.10/a.jpg') == '')
check('a link with a password is refused', vet('https://u:p@cdn.pos.example/a.jpg') == '')
check('another scheme is refused', vet('file:///etc/passwd') == '')

saved_public_ip = bot_images._public_ip
# Nothing resolves "cdn.test", so the download only reaches the server if it connects to the
# address it vetted (pinned) instead of looking the name up again.
bot_images._public_ip = lambda host, port: '127.0.0.1' if host in ('127.0.0.1', 'cdn.test') else ''
pinned_path = fetch(f'http://cdn.test:{PORT}/img-pinned')
check(
    'the fetch connects to the vetted address, not a fresh lookup',
    pinned_path.endswith('.png'),
    pinned_path,
)
check('past the deadline nothing is fetched', fetch(BASE + '/img-late', time.monotonic() - 1) == '')
cached_path = fetch(BASE + '/img1')
check(
    'a public image downloads into the cache',
    cached_path.endswith('.png') and open(cached_path, 'rb').read() == PNG_BYTES,
    cached_path,
)
check('outside any brain', cached_path.startswith(str(bot_images.cache_dir())))
check('the same link is reused', fetch(BASE + '/img1') == cached_path)
check('a web page is not an image', fetch(BASE + '/page') == '')
check('too big is refused', fetch(BASE + '/big') == '')
check('a redirect to a private address is refused', fetch(BASE + '/redirect-private') == '')
check('a missing image is refused', fetch(BASE + '/nothing') == '')
bot_images._public_ip = saved_public_ip
bot_images.FETCH_PORTS = saved_ports
server.shutdown()

# 4. The instructions given to the Agent.
hint = bot_images.PROMPT_HINT
check("the Agent learns a tool's photo link may be sent", 'tool' in hint and 'POS' in hint)
check('and to say plainly when there is none', 'cannot send one' in hint)
check('never a link the customer typed', 'customer typed' in hint)
check('no long dash in the hint', '\u2014' not in hint and '\u2013' not in hint)

print()
if failures:
    print(f'{len(failures)} FAIL: {failures}')
    sys.exit(1)
print('all ok')
