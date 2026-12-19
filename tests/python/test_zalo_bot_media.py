"""Zalo Bot photos and voice notes: the turn gets the real bytes, or a note saying which step broke.

    python tests/run.py zalo_bot_media      (offline: a MockTransport plays the Zalo file server)

Why this exists: an owner sent three photos and each landed as an empty `inbox/zalo/zalo_<id>.jpg`
while the model was told "đã tải về". The file server had answered 202, or 200 with no body, because
the photo was still being prepared, and a plain `client.get` saved whatever arrived. What is pinned:
  0. photos and voice notes are fetched on the gateway client (it follows HTTPS_PROXY, which some
     servers need to reach the internet), never on the direct pinned-IP `fetch_file`;
  1. an empty or 202 answer is retried, plain and then with browser headers, after short waits;
  2. only a real image is written and announced; its first bytes pick the suffix and no `.part` stays;
  3. speech-to-text never receives an error page or an empty body, and the note names the step;
  4. failure logs show host, status, content type and size, but never the signed link;
  5. `fetch_file` (documents, videos, personal Zalo) also waits out a 202 within Retry-After and its
     time budget;
  6. `read_reference_image` rejects a 0-byte file, and `video_vision.probe` uses the stream duration,
     then the packet count, so a clip without a container duration keeps more than its first frame.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import io
import itertools
import os
import tempfile
from pathlib import Path
from urllib.parse import urlparse

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-zbm-'))

import conversations  # noqa: E402
import httpx  # noqa: E402
import image_gen  # noqa: E402
import stt  # noqa: E402
import video_vision  # noqa: E402
import vision_input  # noqa: E402
import zalo_attachments  # noqa: E402
import zalo_bot as zb  # noqa: E402
import zalo_oa_bot  # noqa: E402

failed_names = []


def check(name, cond, extra=''):
    detail = f'  [{str(extra)[:300]}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failed_names.append(name)


WORK = Path(tempfile.mkdtemp(prefix='zalo-bot-media-'))
SIGNATURE = 'sig=TOPSECRET123'
JPEG_BYTES = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00' + b'\x00' * 64 + b'\xff\xd9'
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64
OGG_BYTES = b'OggS\x00\x02' + b'\x00' * 64
FORBIDDEN_PAGE = b'<html><body><h1>403 Forbidden</h1></body></html>'
STILL_PREPARING = (202, {'content-length': '0'}, b'')

# Path on the fake CDN -> a (status, headers, body) answer, a list of answers served in turn (the
# last one repeats), or a function that builds the response itself.
cdn_routes = {}
cdn_requests = []  # (path, headers) for each request the fake CDN received
waits_taken = []
inbox_numbers = itertools.count()


def fake_cdn(request: httpx.Request) -> httpx.Response:
    cdn_requests.append((request.url.path, dict(request.headers)))
    answer = cdn_routes[request.url.path]
    if callable(answer):
        return answer(request)
    if isinstance(answer, list):
        answer = answer.pop(0) if len(answer) > 1 else answer[0]
    status, headers, body = answer
    return httpx.Response(status, headers=headers, content=body)


async def record_wait(seconds):
    waits_taken.append(seconds)


zb._sleep = record_wait


async def direct_download_not_allowed(*args, **kwargs):
    raise AssertionError('photos and voice messages must not use the direct pinned-IP downloader')


def new_bot(**options):
    inbox = WORK / f'inbox-{next(inbox_numbers)}' / 'zalo'
    return zb.ZaloBot('123:abc', '', None, download_dir=str(inbox), **options), inbox


def deliver(kind, field, path, status=200, headers=None, body=b'', link_path='', **bot_options):
    """Feed one message whose `field` points at `path` to a fresh bot, whose gateway client talks
    to the fake CDN. Returns (text for the engine, inbox folder, captured stderr)."""
    current = cdn_routes.get(path)
    if not (isinstance(current, list) or callable(current)):
        content_type = headers if headers is not None else {'content-type': 'image/jpeg'}
        cdn_routes[path] = (status, content_type, body)
    bot, inbox = new_bot(**bot_options)
    message = {
        'message_id': 'fcb4f49050dd04845dcb',
        'chat': {'id': 'c1'},
        'from': {'id': 'c1'},
        field: f'https://zalo-cdn.example{link_path or path}?{SIGNATURE}',
    }

    async def ingest():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake_cdn)) as client:
            return await bot._ingest_attachment(client, kind, message)

    saved_fetch = zalo_attachments.fetch_file
    saved_target = zalo_attachments.public_target
    zalo_attachments.fetch_file = direct_download_not_allowed
    zalo_attachments.public_target = direct_download_not_allowed
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr):
            text = asyncio.run(ingest())
    finally:
        zalo_attachments.fetch_file = saved_fetch
        zalo_attachments.public_target = saved_target
    return text, inbox, stderr.getvalue()


def deliver_photo(path, status=200, headers=None, body=b'', link_path=''):
    return deliver(zb.SK_ANH, 'photo_url', path, status, headers, body, link_path)


def inbox_files(inbox):
    folder = Path(inbox)
    return sorted(folder.glob('*')) if folder.exists() else []


def gateway_client_only():
    source = (ROOT / 'server' / 'zalo_bot.py').read_text(encoding='utf-8')
    check('the bot never opens a client that skips HTTPS_PROXY', 'trust_env=False' not in source)
    media_code = (
        source.split('async def fetch_media(', 1)[1].split('\ndef ', 1)[0]
        + source.split('async def _media_tries(', 1)[1].split('\nasync def ', 1)[0]
    )
    check(
        'fetch_media uses the client handed to it and stays out of zalo_attachments',
        'client.get(' in media_code
        and 'zalo_attachments' not in media_code
        and 'fetch_file' not in media_code,
    )
    cdn_requests.clear()
    text, _inbox, _err = deliver_photo('/via-gateway.jpg', body=JPEG_BYTES)
    check(
        'the photo goes through the gateway client (the direct path would have raised)',
        [path for path, _headers in cdn_requests] == ['/via-gateway.jpg'] and 'đã tải về' in text,
        (cdn_requests, text),
    )


def empty_body_every_time():
    cdn_requests.clear()
    waits_taken.clear()
    text, inbox, err = deliver_photo('/empty.jpg', body=b'')
    check(
        'empty body: the inbox stays empty (no 0-byte .jpg)',
        inbox_files(inbox) == [],
        inbox_files(inbox),
    )
    check(
        "empty body: the turn hears the download failed instead of 'đã tải về'",
        'đã tải về' not in text and 'could NOT download' in text and 'not ready' in text,
        text,
    )
    check(
        'empty body: the model is warned not to say it saw the photo',
        'do not claim to have seen it' in text,
        text,
    )
    check(
        'empty body: tried plain and with browser headers, one short wait per round',
        len(cdn_requests) == 2 * (1 + len(zb.MEDIA_RETRY_WAITS))
        and waits_taken == list(zb.MEDIA_RETRY_WAITS)
        and sum(waits_taken) <= 5,
        (len(cdn_requests), waits_taken),
    )
    plain_headers = cdn_requests[0][1]
    browser_headers = cdn_requests[1][1]
    check(
        '...each round asks a second time dressed as the Zalo web app',
        browser_headers.get('referer') == zalo_oa_bot.BROWSER_HEADERS['Referer']
        and 'referer' not in plain_headers,
        cdn_requests[:2],
    )
    check(
        'the failure log gives host, status and size',
        'host=zalo-cdn.example' in err and 'status=200' in err and 'bytes=0' in err,
        err,
    )
    check(
        'the signed link appears in neither the log nor the turn',
        SIGNATURE not in err and SIGNATURE not in text,
        err,
    )
    check(
        'the inbox still files the failed message as a photo',
        conversations.loai_tin_tu_chu(text) == 'image',
        text,
    )


def real_photos_are_kept():
    text, inbox, err = deliver_photo('/ok.jpg', body=JPEG_BYTES)
    kept = inbox_files(inbox)
    check(
        'a JPEG is saved as exactly one non-empty file',
        len(kept) == 1 and kept[0].stat().st_size == len(JPEG_BYTES),
        kept,
    )
    check(
        '...named zalo_<id>.jpg, with its path in the announcement',
        kept
        and kept[0].name == 'zalo_fcb4f49050dd04845dcb.jpg'
        and f'đã tải về: {kept[0]}' in text,
        text,
    )
    check('...with no .part file left over', not any(p.name.endswith('.part') for p in kept), kept)
    check('...and a silent log when it works', err == '', err)
    check(
        "...and the bot's vision step finds the image",
        len(vision_input.take_image_markers(text, inbox.parent)[1]) == 1,
        text,
    )

    _text, inbox, _err = deliver_photo(
        '/real-png.jpg', headers={'content-type': 'application/octet-stream'}, body=PNG_BYTES
    )
    kept = inbox_files(inbox)
    check(
        'PNG bytes behind a .jpg link and a generic type are saved as .png',
        len(kept) == 1 and kept[0].suffix == '.png',
        kept,
    )

    cdn_routes['/moved.jpg'] = (302, {'location': '/final.png'}, b'')
    text, inbox, _err = deliver_photo(
        '/final.png', headers={'content-type': 'image/png'}, body=PNG_BYTES, link_path='/moved.jpg'
    )
    check(
        'the bot follows a redirect and keeps the image',
        inbox_files(inbox) and inbox_files(inbox)[0].suffix == '.png',
        text,
    )


def connection_refused(request):
    raise httpx.ConnectError(f'connection refused for {request.url}')


def bad_answers_are_refused():
    text, inbox, err = deliver_photo(
        '/html.jpg', headers={'content-type': 'text/html'}, body=FORBIDDEN_PAGE
    )
    check(
        'an HTML error page in place of a photo is not saved',
        inbox_files(inbox) == [],
        inbox_files(inbox),
    )
    check(
        '...the turn says it is not a readable image',
        'NOT a readable image' in text and 'đã tải về' not in text,
        text,
    )
    check('...and the log omits the link', 'dropped' in err and SIGNATURE not in err, err)

    text, inbox, err = deliver_photo('/gone.jpg', status=403, body=FORBIDDEN_PAGE)
    check(
        'HTTP 403: nothing saved and the status is named',
        inbox_files(inbox) == [] and 'HTTP 403' in text,
        text,
    )
    check(
        'HTTP 403: the log has the status and no link',
        'status=403' in err and SIGNATURE not in err,
        err,
    )

    normal_cap = zb.MAX_TAI_MB
    zb.MAX_TAI_MB = 1
    try:
        text, inbox, err = deliver_photo('/big.jpg', body=JPEG_BYTES + b'\x00' * (1024 * 1024))
    finally:
        zb.MAX_TAI_MB = normal_cap
    check(
        'a photo above the size cap is refused and not saved',
        inbox_files(inbox) == [] and 'lớn hơn 1MB' in text,
        text,
    )

    cdn_routes['/down.jpg'] = connection_refused
    text, inbox, err = deliver_photo('/down.jpg')
    check(
        'a network failure is reported by its class, never with the link httpx puts in the message',
        'network error (ConnectError)' in text
        and SIGNATURE not in text
        and SIGNATURE not in err
        and inbox_files(inbox) == [],
        text,
    )


async def answer_too_late(request):
    await asyncio.sleep(2)
    return httpx.Response(200, content=JPEG_BYTES)


def cdn_still_preparing():
    # What the owner's live test showed: photo-stal-*.zdn.vn first replies 202 with no body.
    waits_taken.clear()
    cdn_routes['/late.jpg'] = [
        STILL_PREPARING,
        STILL_PREPARING,
        (200, {'content-type': 'image/jpeg'}, JPEG_BYTES),
    ]
    text, inbox, _err = deliver_photo('/late.jpg')
    kept = inbox_files(inbox)
    check(
        '202, 202, then 200: the photo arrives and is saved non-empty as .jpg',
        len(kept) == 1
        and kept[0].stat().st_size == len(JPEG_BYTES)
        and kept[0].suffix == '.jpg'
        and 'đã tải về' in text,
        (kept, text),
    )
    check('...after a single short wait', waits_taken == [zb.MEDIA_RETRY_WAITS[0]], waits_taken)

    cdn_routes['/accepted-body.jpg'] = [
        (202, {'content-type': 'application/json'}, b'{"status":"processing"}'),
        (200, {'content-type': 'image/jpeg'}, JPEG_BYTES),
    ]
    text, inbox, _err = deliver_photo('/accepted-body.jpg')
    check(
        'a 202 never counts as the file, even when it has a body',
        len(inbox_files(inbox)) == 1 and inbox_files(inbox)[0].stat().st_size == len(JPEG_BYTES),
        text,
    )

    cdn_routes['/never.jpg'] = [STILL_PREPARING]
    text, inbox, err = deliver_photo('/never.jpg')
    check(
        'a 202 that never clears: nothing saved and the turn says the file was not ready',
        inbox_files(inbox) == []
        and 'HTTP 202' in text
        and 'not ready' in text
        and 'đã tải về' not in text,
        text,
    )
    check(
        '...logged as status=202 bytes=0 with no link',
        'status=202' in err and 'bytes=0' in err and SIGNATURE not in err,
        err,
    )

    normal_budget = zb.MEDIA_BUDGET_SECONDS
    zb.MEDIA_BUDGET_SECONDS = 0.2
    cdn_routes['/hang.jpg'] = answer_too_late
    try:
        text, inbox, _err = deliver_photo('/hang.jpg')
    finally:
        zb.MEDIA_BUDGET_SECONDS = normal_budget
    check(
        'retries included, the download never outlives its time budget',
        'no file within 0.2 seconds' in text and inbox_files(inbox) == [],
        text,
    )


def voice_notes():
    heard = []

    async def transcribe(data, name):
        heard.append(data)
        return {'ok': True, 'text': 'doanh thu hôm nay'}

    def deliver_voice(path, **answer):
        return deliver(zb.SK_VOICE, 'voice_url', path, stt_fn=transcribe, **answer)

    text, _inbox, err = deliver_voice(
        '/expired.aac', headers={'content-type': 'text/plain'}, body=b'Expired'
    )
    check(
        'a text/plain error in place of a voice note is never sent to speech-to-text',
        heard == []
        and 'error page instead of the recording' in text
        and stt.MARK_THOAI not in text,
        text,
    )
    check(
        '...the log has its type and no link',
        'type=text/plain' in err and SIGNATURE not in err,
        err,
    )
    check(
        '...and the inbox still files it as a voice message',
        conversations.loai_tin_tu_chu(text) == 'audio',
        text,
    )

    text, _inbox, _err = deliver_voice(
        '/json.aac',
        headers={'content-type': 'application/octet-stream'},
        body=b'  {"error": -201, "message": "expired"}',
    )
    check(
        'a JSON error with a binary type is refused as well',
        heard == [] and 'error page' in text,
        text,
    )

    waits_taken.clear()
    cdn_routes['/late.ogg'] = [STILL_PREPARING, (200, {'content-type': 'audio/ogg'}, OGG_BYTES)]
    text, inbox, _err = deliver_voice('/late.ogg')
    check(
        'a voice note that is ready on the second request gets transcribed',
        heard == [OGG_BYTES] and text.startswith(stt.MARK_THOAI) and 'doanh thu hôm nay' in text,
        (heard, text),
    )
    check('...and leaves no recording in the inbox', inbox_files(inbox) == [], inbox_files(inbox))

    heard.clear()
    text, _inbox, _err = deliver_voice(
        '/empty.ogg', headers={'content-type': 'audio/ogg'}, body=b''
    )
    check(
        'an empty voice body blames the download, not the transcription',
        heard == [] and 'could NOT download the recording' in text and 'nghe hỏng' not in text,
        text,
    )


RealAsyncClient = httpx.AsyncClient


def client_on_fake_cdn(*args, **kwargs):
    kwargs.pop('limits', None)
    return RealAsyncClient(*args, transport=httpx.MockTransport(fake_cdn), **kwargs)


async def resolve_as_public(url):
    return urlparse(url).hostname, '93.184.216.34'


def fetch_file_waits_too():
    normal_backoff = zalo_attachments.ACCEPTED_BACKOFF
    saved_target = zalo_attachments.public_target
    zalo_attachments.ACCEPTED_BACKOFF = (0.01, 0.01, 0.01, 0.01)
    httpx.AsyncClient = client_on_fake_cdn
    zalo_attachments.public_target = resolve_as_public
    try:
        cdn_routes['/quote.txt'] = [
            STILL_PREPARING,
            STILL_PREPARING,
            (200, {'content-type': 'text/plain'}, b'gia 45000'),
        ]
        bot, _inbox = new_bot()
        document = {
            'message_id': 'd1',
            'chat': {'id': 'c1'},
            'file_url': f'https://zalo-cdn.example/quote.txt?{SIGNATURE}',
            'file_name': 'quote.txt',
        }
        doc_text = asyncio.run(bot._ingest_attachment(None, zb.SK_UNSUPPORTED, document))

        cdn_routes['/never.pdf'] = [STILL_PREPARING]
        never_link = {'url': f'https://zalo-cdn.example/never.pdf?{SIGNATURE}', 'name': 'never.pdf'}
        saved, reason = asyncio.run(zalo_attachments.fetch_file(never_link, WORK / 'never'))

        cdn_routes['/late.mp4'] = [
            (202, {'retry-after': '0'}, b''),
            (200, {'content-type': 'video/mp4'}, b'\x00\x00\x00\x18ftypmp42'),
        ]
        clip_link = {'url': 'https://zalo-cdn.example/late.mp4', 'name': 'c.mp4'}
        clip, clip_reason = asyncio.run(zalo_attachments.fetch_file(clip_link, WORK / 'clip'))
    finally:
        httpx.AsyncClient = RealAsyncClient
        zalo_attachments.public_target = saved_target
        zalo_attachments.ACCEPTED_BACKOFF = normal_backoff

    check(
        'a document that answers 202, 202, then 200 gets read', '"gia 45000"' in doc_text, doc_text
    )
    check(
        'a file stuck on 202 is refused as not ready and leaves nothing behind',
        saved is None
        and 'HTTP 202' in reason
        and 'not ready' in reason
        and not any((WORK / 'never').glob('*')),
        reason,
    )
    check('...and the reason does not quote the link', SIGNATURE not in reason, reason)
    check(
        'a video that first answers 202 is saved in full',
        clip is not None and clip.stat().st_size > 0 and clip_reason == '',
        clip_reason,
    )
    retry_after = zalo_attachments.retry_after
    check(
        'a numeric Retry-After is used, kept between 0.5 and 5',
        retry_after('2', 0.8) == 2.0
        and retry_after('0', 0.8) == 0.5
        and retry_after('120', 0.8) == 5.0,
    )
    check(
        'no Retry-After, or a date, means the backoff step is used',
        retry_after(None, 0.8) == 0.8 and retry_after('Wed, 21 Oct 2015 07:28:00 GMT', 1.5) == 1.5,
    )
    half_budget = zalo_attachments.TIMEOUT / 2
    check(
        'all 202 waits fit in the download budget, even if every Retry-After is the maximum',
        sum(normal_backoff) < half_budget and len(normal_backoff) * 5.0 < half_budget,
    )


def reference_image_guard():
    vault = WORK / 'vault'
    zalo_inbox = vault / 'inbox' / 'zalo'
    zalo_inbox.mkdir(parents=True)
    (zalo_inbox / 'empty.jpg').write_bytes(b'')
    result = image_gen.read_reference_image('inbox/zalo/empty.jpg', str(vault))
    error = result.get('error', '')
    check(
        'read_reference_image turns down a 0-byte image instead of an empty data URL',
        result.get('ok') is False and ('0 byte' in error or '0 bytes' in error),
        result,
    )
    (zalo_inbox / 'ok.jpg').write_bytes(JPEG_BYTES)
    check(
        '...while a real image still loads',
        image_gen.read_reference_image('inbox/zalo/ok.jpg', str(vault)).get('ok') is True,
    )


def probe_with(fake_ffprobe, file_name):
    original = video_vision._run
    video_vision._run = fake_ffprobe
    try:
        return asyncio.run(video_vision.probe(Path(file_name)))
    finally:
        video_vision._run = original


def video_probe_fallbacks():
    async def stream_durations_only(*args, timeout=0):
        return (
            0,
            b'{"format": {}, "streams": [{"codec_type": "video", "duration": "5.000000"},'
            b' {"codec_type": "audio", "duration": "4.98"}]}',
            '',
        )

    info = probe_with(stream_durations_only, 'x.mp4')
    check(
        'probe: without a container duration the longest stream decides',
        info['duration'] == 5.0 and info['video'] and info['audio'],
        info,
    )
    times = video_vision.frame_times(info['duration'])
    check(
        '...so the frames cover the clip instead of one frame at 0:00',
        len(times) == 4 and max(times) > 2.0,
        times,
    )

    ffprobe_calls = []

    async def packets_only(*args, timeout=0):
        ffprobe_calls.append(args)
        if '-count_packets' in args:
            return (
                0,
                b'{"streams": [{"nb_read_packets": "125", "avg_frame_rate": "25/1", "r_frame_rate": "25/1"}]}',
                '',
            )
        return (
            0,
            b'{"format": {}, "streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}',
            '',
        )

    info = probe_with(packets_only, 'x.webm')
    check(
        'probe: no container or stream duration, so packets divided by frame rate',
        info['duration'] == 5.0,
        info,
    )
    check(
        '...and packets are counted only when nothing else worked',
        len(ffprobe_calls) == 2 and '-count_packets' in ffprobe_calls[1],
        ffprobe_calls,
    )

    async def container_duration(*args, timeout=0):
        ffprobe_calls.append(args)
        return (
            0,
            b'{"format": {"duration": "7.5"}, "streams": [{"codec_type": "video", "duration": "N/A"}]}',
            '',
        )

    ffprobe_calls.clear()
    info = probe_with(container_duration, 'x.mp4')
    check(
        'probe: the container duration still comes first, in a single ffprobe call',
        info['duration'] == 7.5 and len(ffprobe_calls) == 1,
        info,
    )
    check(
        'an unusable frame rate reads as 0 rather than crashing',
        video_vision._rate('0/0') == 0.0
        and video_vision._rate('x') == 0.0
        and video_vision._rate('30000/1001') > 29.9,
    )


gateway_client_only()
empty_body_every_time()
real_photos_are_kept()
bad_answers_are_refused()
cdn_still_preparing()
voice_notes()
fetch_file_waits_too()
reference_image_guard()
video_probe_fallbacks()

if failed_names:
    print(f'FAIL - test_zalo_bot_media: {len(failed_names)} failed')
    raise SystemExit(1)
print('ok - test_zalo_bot_media')
