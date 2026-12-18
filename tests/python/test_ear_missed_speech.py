"""The dashboard mic does not settle for an ear that dropped part of the
sentence.

    python tests/run.py ear_missed_speech      (no network: every ear is faked)

The browser sends its own draft with the recording (POST /stt). Before the
fix, one answer of the first ear decided: an ear that heard 2 words where
the draft had 9 failed the draft check, no other ear was asked and the owner
got the browser's draft, often itself incomplete, so they said it again.
Pins:
  - an ear that heard under half the draft's words is asked once more, and
    the longer answer is used;
  - an ear whose text fails the draft check hands the sentence to the next
    ear, not straight to the draft;
  - an ear that heard nothing while the draft has words is asked again and
    then hands over;
  - one extra try per sentence at most, and never for a short draft or no
    draft (silence stays silence);
  - the offline Whisper, when installed, is the last ear of the chain, as
    for voice messages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ear-missed-'))

import local_stt  # noqa: E402
import stt  # noqa: E402
import voice_ear  # noqa: E402

_failures = []


def expect(name, cond, got=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(got) + ']') if got and not cond else '')
    )
    if not cond:
        _failures.append(name)


DRAFT = 'anh muốn xem doanh thu tuần này của cửa hàng'  # 10 words
FULL = 'Anh muốn xem doanh thu tuần này của cửa hàng.'
CUT = 'Anh muốn.'
OTHER = 'Cảm ơn các bạn đã theo dõi kênh của mình nhé hẹn gặp lại'
CALLS = []
REPLIES = {}  # ear -> list of answers, one per call (the last one repeats)


def ok(text):
    return {'ok': True, 'text': text, 'model': 'm'}


SILENT = {'ok': False, 'ly_do': 'khong_nghe_ro', 'noi_voi_naota': 'x'}
DOWN = {'ok': False, 'ly_do': 'loi', 'noi_voi_naota': 'x'}


def fake(name):
    async def run(*a, **k):
        CALLS.append(name)
        lst = REPLIES.get(name) or [ok(FULL)]
        return lst.pop(0) if len(lst) > 1 else lst[0]

    return run


async def fake_creds():
    return {'access_token': 'tok', 'account_id': 'acct_1'}


_stored = (
    stt.chatgpt_nghe,
    stt.groq_nghe,
    voice_ear.chatgpt_creds,
    local_stt.installed,
    local_stt.transcribe,
)
stt.chatgpt_nghe, stt.groq_nghe = fake('chatgpt'), fake('groq')
voice_ear.chatgpt_creds = fake_creds
local_stt.installed = lambda: False
local_stt.transcribe = fake('local')
SETTINGS = {'model': {'openai_oauth': {'access_token': 'tok'}, 'groq_api_key': 'g'}, 'voice': {}}


def hear(draft=DRAFT, fallbacks=(), **answers):
    CALLS.clear()
    REPLIES.clear()
    REPLIES.update({k: list(value) for k, value in answers.items()})
    return asyncio.run(
        voice_ear.transcribe_upload(
            SETTINGS,
            b'x' * 3000,
            'voice.webm',
            'auto',
            draft,
            provider='chatgpt',
            fallbacks=fallbacks,
        )
    )


try:
    # 1. The reporter's case: the ChatGPT plan is the only ear and its first
    #    answer drops most of the sentence.
    res = hear(chatgpt=[ok(CUT), ok(FULL)])
    expect(
        'only ear, 2 of 10 words: asked once more and the full sentence is used',
        res['ok'] and res['text'] == FULL and CALLS == ['chatgpt', 'chatgpt'],
        (CALLS, res),
    )
    res = hear(chatgpt=[ok(CUT), ok(CUT), ok(FULL)])
    expect(
        'still cut after the second try: the draft stays (lech_ban_nhap), no third call',
        not res['ok'] and res['ly_do'] == 'lech_ban_nhap' and CALLS == ['chatgpt', 'chatgpt'],
        (CALLS, res),
    )

    # 2. A short answer that still passes the draft check is not taken as it
    #    is.
    half = 'Anh muốn xem doanh.'  # 4 of 10 words, still close enough to pass the draft check
    res = hear(chatgpt=[ok(half), ok(FULL)])
    expect(
        'cut short but similar: asked again, the longer answer wins',
        res['ok'] and res['text'] == FULL and CALLS == ['chatgpt', 'chatgpt'],
        (CALLS, res),
    )
    res = hear(chatgpt=[ok(half), ok(CUT)])
    expect(
        'the second try is shorter: the first answer stays',
        res['ok'] and res['text'] == half,
        (CALLS, res),
    )

    # 3. An ear that disagrees with the draft hands the sentence to the next
    #    ear.
    res = hear(fallbacks=['groq'], chatgpt=[ok(OTHER)], groq=[ok(FULL)])
    expect(
        'draft check failed: the next ear hears it',
        res['ok'] and res['text'] == FULL and CALLS == ['chatgpt', 'groq'],
        (CALLS, res),
    )
    res = hear(fallbacks=['groq'], chatgpt=[ok(OTHER)], groq=[ok(OTHER)])
    expect(
        'every ear disagrees: the draft stays',
        not res['ok'] and res['ly_do'] == 'lech_ban_nhap',
        (CALLS, res),
    )
    res = hear(fallbacks=['groq'], chatgpt=[ok(CUT)], groq=[ok(CUT)])
    expect(
        'one extra try per sentence: the second ear is not asked twice',
        CALLS == ['chatgpt', 'chatgpt', 'groq'] and not res['ok'],
        (CALLS, res),
    )

    # 4. Nothing heard while the browser heard a whole sentence.
    res = hear(fallbacks=['groq'], chatgpt=[SILENT], groq=[ok(FULL)])
    expect(
        'ear silent, draft has words: asked again, then the next ear',
        res['ok'] and res['text'] == FULL and CALLS == ['chatgpt', 'chatgpt', 'groq'],
        (CALLS, res),
    )
    res = hear(draft='', fallbacks=['groq'], chatgpt=[SILENT])
    expect(
        'silence with no draft stays silence: one call',
        CALLS == ['chatgpt'] and not res['ok'],
        (CALLS, res),
    )
    res = hear(draft='ừ đúng rồi', fallbacks=['groq'], chatgpt=[SILENT])
    expect(
        'a short draft does not count as missed speech',
        CALLS == ['chatgpt'] and not res['ok'],
        (CALLS, res),
    )

    # 5. Nothing changes for an ear that heard the sentence.
    res = hear(chatgpt=[ok(FULL)])
    expect(
        'a full answer: one call, used as it is',
        res['ok'] and res['text'] == FULL and CALLS == ['chatgpt'],
        CALLS,
    )
    res = hear(draft='', chatgpt=[ok(CUT)])
    expect('no draft: nothing to compare, one call', res['ok'] and CALLS == ['chatgpt'], CALLS)

    # 6. The offline Whisper is the last ear when installed, and only when
    #    the browser has no draft to fall back on
    # (its recognizer died): it can hold its global lock for minutes, long
    # after the browser stops waiting.
    local_stt.installed = lambda: True
    res = hear(draft='', chatgpt=[DOWN], local=[ok(FULL)])
    expect(
        'no draft, ChatGPT down, offline Whisper installed: it hears the sentence',
        res['ok'] and res['text'] == FULL and CALLS == ['chatgpt', 'local'],
        (CALLS, res),
    )
    res = hear(draft='', fallbacks=['groq'], chatgpt=[DOWN], groq=[DOWN], local=[ok(FULL)])
    expect(
        'offline Whisper comes after every network ear',
        CALLS == ['chatgpt', 'groq', 'local'] and res['ok'],
        CALLS,
    )
    res = hear(fallbacks=['groq'], chatgpt=[ok(OTHER)], groq=[ok(OTHER)], local=[ok(FULL)])
    expect(
        'with a draft the offline Whisper is not asked: the draft is kept',
        CALLS == ['chatgpt', 'groq'] and not res['ok'],
        (CALLS, res),
    )
    local_stt.installed = lambda: False
    res = hear(chatgpt=[DOWN])
    expect('not installed: never asked', CALLS == ['chatgpt'] and not res['ok'], CALLS)
finally:
    (
        stt.chatgpt_nghe,
        stt.groq_nghe,
        voice_ear.chatgpt_creds,
        local_stt.installed,
        local_stt.transcribe,
    ) = _stored

print('\nALL PASS' if not _failures else f'\nFAILED ({len(_failures)})')
raise SystemExit(1 if _failures else 0)
