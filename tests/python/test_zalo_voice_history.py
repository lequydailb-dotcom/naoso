"""zalo_get_history: voice notes come back with what was said in them (zalo_voice_history).

    python tests/run.py zalo_voice_history

Offline: both the downloader and the speech-to-text "ear" are fakes. What this pins down:
a `chat.voice` message gains `transcript` while text messages stay as they are; one link is
transcribed only once (cache); each call handles at most MAX_NEW new links, newest first; with
no ear the result says `transcript_error` rather than guessing; a link outside Zalo's CDN is never
downloaded; through the hub, internal callers see the raw result and only a model sees transcripts.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-zvoice-'))

import zalo_attachments  # noqa: E402
import zalo_voice_history as zv  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


downloaded_urls = []
transcribed_names = []


async def fake_download(info, inbox, max_bytes=0):
    downloaded_urls.append(info['url'])
    saved = Path(inbox) / info['name']
    saved.write_bytes(b'AAC' + info['url'].encode())
    return str(saved), ''


async def fake_ear(data, name):
    transcribed_names.append(name)
    return {'ok': True, 'text': 'chị nói ' + name}


async def ear_that_hears_nothing(data, name):
    return {'ok': False, 'ly_do': 'khong_nghe_ro'}


zalo_attachments.fetch_file = fake_download
zv.HEAR = fake_ear
zv.CACHE_FILE = Path(os.environ['NAOTA_STATE_DIR']) / 'zv.json'


def voice_note(number, host='voice-aac-dl.zdn.vn'):
    url = f'https://{host}/1/v{number}.aac'
    return {
        'msgId': str(number),
        'type': 'chat.voice',
        'text': url,
        'attachment': {'type': 'chat.voice', 'url': url},
    }


def history_payload(messages):
    body = {'threadId': '1', 'messages': messages, 'sync': {'complete': True}}
    return json.dumps(body, ensure_ascii=False)


def enrich_messages(messages):
    """Run the enricher on a history payload and hand back the decoded result."""
    return json.loads(asyncio.run(zv.enrich(history_payload(messages))))


def with_ear(ear, messages):
    """Enrich using a different ear, restoring the normal fake afterwards."""
    zv.HEAR = ear
    try:
        return enrich_messages(messages)
    finally:
        zv.HEAR = fake_ear


# A voice note next to a text message.
result = enrich_messages([{'msgId': 't', 'type': 'text', 'text': 'chào em'}, voice_note(1)])
check(
    'the voice note gains a transcript', result['messages'][1].get('transcript') == 'chị nói v1.aac'
)
check('the text message is left alone', 'transcript' not in result['messages'][0])
check('a note explains what a transcript is', 'sai' in result.get('transcript_note', ''))

# The same link again is served from the cache.
ear_calls_so_far = len(transcribed_names)
result = enrich_messages([voice_note(1)])
check(
    'a link is transcribed once (cache)',
    len(transcribed_names) == ear_calls_so_far
    and result['messages'][0]['transcript'] == 'chị nói v1.aac',
)

# Six fresh links: only MAX_NEW are transcribed, newest first.
transcribed_names.clear()
result = enrich_messages([voice_note(n) for n in range(10, 16)])
check('no more than MAX_NEW new links per call', len(transcribed_names) == zv.MAX_NEW)
check(
    'the newest are transcribed first',
    result['messages'][-1].get('transcript') and 'transcript_error' in result['messages'][0],
)

# A host outside Zalo's CDN.
downloaded_urls.clear()
result = enrich_messages([voice_note(99, host='evil.example.com')])
check(
    'a link off the Zalo CDN is never downloaded',
    not downloaded_urls and 'transcript' not in result['messages'][0],
)

# No ear installed at all.
first = with_ear(None, [voice_note(200)])['messages'][0]
check(
    'no ear -> transcript_error, never a guess',
    'transcript' not in first and 'bộ nghe' in first.get('transcript_error', ''),
)

# An ear that could not make anything out.
first = with_ear(ear_that_hears_nothing, [voice_note(300)])['messages'][0]
check('an unheard note says why', 'không nghe ra' in first.get('transcript_error', ''))
cached = json.loads(zv.CACHE_FILE.read_text('utf-8'))
check('a failed attempt is not cached', 'https://voice-aac-dl.zdn.vn/1/v300.aac' not in cached)

check('a non-history string passes through', asyncio.run(zv.enrich('ERROR: boom')) == 'ERROR: boom')
check('a non-string passes through', asyncio.run(zv.enrich({'a': 1})) == {'a': 1})

# Via the hub: an internal caller sees the raw result, a model's turn sees the transcript.
import mcp_hub  # noqa: E402
import tool_result_shaper  # noqa: E402

raw_history = history_payload([voice_note(400)])


async def upstream_tool(args):
    return raw_history


shaped_tool = mcp_hub._shaped_call(
    upstream_tool,
    {'conn': {'id': 'zalo-x'}, 'tool': 'zalo_get_history'},
    'zalo-x__zalo_get_history',
    '',
)


def call_as(audience):
    original = tool_result_shaper.audience
    tool_result_shaper.audience = lambda: audience
    try:
        return asyncio.run(shaped_tool({}))
    finally:
        tool_result_shaper.audience = original


check('an internal caller gets the raw result', call_as('') == raw_history)
model_view = call_as('model')
model_text = (
    model_view if isinstance(model_view, str) else json.dumps(model_view, ensure_ascii=False)
)
check('a model gets the transcript', 'chị nói v400.aac' in model_text)

if failures:
    raise SystemExit(f'{len(failures)} FAIL: {failures}')
print('all ok')
