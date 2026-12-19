"""The dashboard mic does not accept an ear that dropped part of the sentence.

Run with: python tests/run.py ear_missed_speech      (no network: every ear is faked)

With each recording the browser sends its own draft (POST /stt). Before the fix the first ear's
single answer was final: an ear that caught 2 words of a 9-word draft failed the draft check, no
other ear was tried, and the owner received the browser draft, often incomplete itself, so they
had to say it again. Pinned here:
  - an ear that caught under half of the draft's words is asked once more, and the longer answer
    wins;
  - an ear whose text fails the draft check passes the sentence to the next ear, not straight to
    the draft;
  - an ear that heard nothing while the draft has words is asked again, then hands over;
  - at most one extra try per sentence, and none for a short draft or no draft (silence stays
    silence);
  - the offline Whisper, when installed, is the last ear in the chain, as for voice messages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ear-missed-'))

import local_stt  # noqa: E402
import stt  # noqa: E402
import voice_ear  # noqa: E402

failed_checks = []


def check(label, passed, seen=''):
    note = '  [' + str(seen) + ']' if seen and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


DRAFT = 'anh muốn xem doanh thu tuần này của cửa hàng'  # 10 words
FULL = 'Anh muốn xem doanh thu tuần này của cửa hàng.'
CUT = 'Anh muốn.'
UNRELATED = 'Cảm ơn các bạn đã theo dõi kênh của mình nhé hẹn gặp lại'
calls = []  # which ear answered, in call order
scripted = {}  # ear -> answers, one per call (the last one keeps repeating)


def heard(text):
    return {'ok': True, 'text': text, 'model': 'm'}


SILENT = {'ok': False, 'ly_do': 'khong_nghe_ro', 'noi_voi_naota': 'x'}
DOWN = {'ok': False, 'ly_do': 'loi', 'noi_voi_naota': 'x'}


def scripted_ear(ear_name):
    async def answer(*args, **kwargs):
        calls.append(ear_name)
        queue = scripted.get(ear_name) or [heard(FULL)]
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    return answer


async def fake_credentials():
    return {'access_token': 'tok', 'account_id': 'acct_1'}


PATCHED = (
    (stt, 'chatgpt_nghe'),
    (stt, 'groq_nghe'),
    (voice_ear, 'chatgpt_creds'),
    (local_stt, 'installed'),
    (local_stt, 'transcribe'),
)
originals = [getattr(module, name) for module, name in PATCHED]
stt.chatgpt_nghe = scripted_ear('chatgpt')
stt.groq_nghe = scripted_ear('groq')
voice_ear.chatgpt_creds = fake_credentials
local_stt.installed = lambda: False
local_stt.transcribe = scripted_ear('local')
SETTINGS = {'model': {'openai_oauth': {'access_token': 'tok'}, 'groq_api_key': 'g'}, 'voice': {}}


def listen(draft=DRAFT, fallbacks=(), **answers):
    calls.clear()
    scripted.clear()
    for ear_name, replies in answers.items():
        scripted[ear_name] = list(replies)
    upload = voice_ear.transcribe_upload(
        SETTINGS, b'x' * 3000, 'voice.webm', 'auto', draft, provider='chatgpt', fallbacks=fallbacks
    )
    return asyncio.run(upload)


def got(result, text):
    return result['ok'] and result['text'] == text


try:
    # 1. The reported case: the ChatGPT plan is the only ear and its first answer loses most words.
    result = listen(chatgpt=[heard(CUT), heard(FULL)])
    check(
        'only ear, 2 of 10 words: asked once more and the full sentence is used',
        got(result, FULL) and calls == ['chatgpt', 'chatgpt'],
        (calls, result),
    )
    result = listen(chatgpt=[heard(CUT), heard(CUT), heard(FULL)])
    check(
        'still cut after the retry: the draft is kept (lech_ban_nhap), no third call',
        not result['ok'] and result['ly_do'] == 'lech_ban_nhap' and calls == ['chatgpt', 'chatgpt'],
        (calls, result),
    )

    # 2. A short answer that still passes the draft check is not taken at face value.
    partial = 'Anh muốn xem doanh.'  # 4 of 10 words, close enough to pass the draft check
    result = listen(chatgpt=[heard(partial), heard(FULL)])
    check(
        'cut short but similar: asked again, the longer answer wins',
        got(result, FULL) and calls == ['chatgpt', 'chatgpt'],
        (calls, result),
    )
    result = listen(chatgpt=[heard(partial), heard(CUT)])
    check('a shorter retry: the first answer is kept', got(result, partial), (calls, result))

    # 3. An ear that disagrees with the draft passes the sentence on.
    result = listen(fallbacks=['groq'], chatgpt=[heard(UNRELATED)], groq=[heard(FULL)])
    check(
        'draft check failed: the next ear listens',
        got(result, FULL) and calls == ['chatgpt', 'groq'],
        (calls, result),
    )
    result = listen(fallbacks=['groq'], chatgpt=[heard(UNRELATED)], groq=[heard(UNRELATED)])
    check(
        'every ear disagrees: the draft is kept',
        not result['ok'] and result['ly_do'] == 'lech_ban_nhap',
        (calls, result),
    )
    result = listen(fallbacks=['groq'], chatgpt=[heard(CUT)], groq=[heard(CUT)])
    check(
        'one extra try per sentence: the second ear is not asked twice',
        calls == ['chatgpt', 'chatgpt', 'groq'] and not result['ok'],
        (calls, result),
    )

    # 4. Nothing heard while the browser caught a whole sentence.
    result = listen(fallbacks=['groq'], chatgpt=[SILENT], groq=[heard(FULL)])
    check(
        'ear silent, draft has words: asked again, then the next ear',
        got(result, FULL) and calls == ['chatgpt', 'chatgpt', 'groq'],
        (calls, result),
    )
    result = listen(draft='', fallbacks=['groq'], chatgpt=[SILENT])
    check(
        'silence with no draft stays silence: a single call',
        calls == ['chatgpt'] and not result['ok'],
        (calls, result),
    )
    result = listen(draft='ừ đúng rồi', fallbacks=['groq'], chatgpt=[SILENT])
    check(
        'a short draft is not treated as missed speech',
        calls == ['chatgpt'] and not result['ok'],
        (calls, result),
    )

    # 5. Nothing changes for an ear that caught the sentence.
    result = listen(chatgpt=[heard(FULL)])
    check('a full answer: one call, used as is', got(result, FULL) and calls == ['chatgpt'], calls)
    result = listen(draft='', chatgpt=[heard(CUT)])
    check('no draft: nothing to compare, one call', result['ok'] and calls == ['chatgpt'], calls)

    # 6. The offline Whisper is the last ear when installed, and only when the browser has no draft
    # to fall back on (its recognizer died): it may hold its global lock for minutes, long after the
    # browser has stopped waiting.
    local_stt.installed = lambda: True
    result = listen(draft='', chatgpt=[DOWN], local=[heard(FULL)])
    check(
        'no draft, ChatGPT down, offline Whisper installed: it catches the sentence',
        got(result, FULL) and calls == ['chatgpt', 'local'],
        (calls, result),
    )
    result = listen(draft='', fallbacks=['groq'], chatgpt=[DOWN], groq=[DOWN], local=[heard(FULL)])
    check(
        'the offline Whisper comes after every network ear',
        calls == ['chatgpt', 'groq', 'local'] and result['ok'],
        calls,
    )
    result = listen(
        fallbacks=['groq'], chatgpt=[heard(UNRELATED)], groq=[heard(UNRELATED)], local=[heard(FULL)]
    )
    check(
        'with a draft the offline Whisper is not asked: the draft is kept',
        calls == ['chatgpt', 'groq'] and not result['ok'],
        (calls, result),
    )
    local_stt.installed = lambda: False
    result = listen(chatgpt=[DOWN])
    check('not installed: never asked', calls == ['chatgpt'] and not result['ok'], calls)
finally:
    for (module, name), original in zip(PATCHED, originals):
        setattr(module, name, original)

print('\nALL PASS' if not failed_checks else f'\nFAILED ({len(failed_checks)})')
raise SystemExit(1 if failed_checks else 0)
