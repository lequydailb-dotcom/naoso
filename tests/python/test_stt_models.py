"""Speech-to-text models follow what each vendor offers today, not a name frozen in Naota.

    python tests/run.py stt_models      (offline: every vendor reply is a stand-in)

The owner wanted Naota to move to a vendor's better ear model on its own when one ships.
What this file pins down:
  - ranking per vendor: the newest full-size model wins; English-only, preview, diarize,
    lite and switched-off models never do;
  - picking a model never blocks a sentence (the default answers, the list loads later);
  - tests never reach a vendor (NAOTA_NO_STT_MODEL_DISCOVERY) and an owner pin beats all;
  - a discovered model the vendor rejects falls back to the default and sits out a day;
  - the Groq, OpenAI and Gemini ears really put the discovered model on the wire;
  - stt_gate scores a newcomer against the model in use on the same clips and only lets it
    in when it is no worse; the verdict is saved to disk and a loser waits a month.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-stt-models-')

import stt  # noqa: E402
import stt_gate  # noqa: E402
import stt_models  # noqa: E402

state_dir = Path(os.environ['NAOTA_STATE_DIR'])
verdicts_file = state_dir / 'stt_models.json'
gate_answer = {'ok': True, 'reason': 'not_worse', 'current': {}, 'candidate': {}}
gate_log = []
original_compare = stt_gate.compare
original_clips = stt_gate.clips
original_tts = stt_gate._tts
original_client = stt.httpx.AsyncClient


async def stub_compare(vendor, key, current, candidate):
    """Stand-in for the scoring step: remember who was compared, answer from gate_answer."""
    gate_log.append((vendor, current, candidate))
    return dict(gate_answer)


stt_gate.compare = stub_compare
failures = []


def check(label, passed, detail=''):
    mark = 'ok   ' if passed else 'FAIL '
    extra = f'  [{detail}]' if detail and not passed else ''
    print(mark + label + extra)
    if not passed:
        failures.append(label)


def run(coro):
    return asyncio.run(coro)


def listing(model_id, created=None, active=None):
    """One row of an OpenAI-style /models answer (Groq uses the same shape)."""
    row = {'id': model_id}
    if created is not None:
        row['created'] = created
    if active is not None:
        row['active'] = active
    return row


def gemini_row(name, method='generateContent'):
    return {'name': 'models/' + name, 'supportedGenerationMethods': [method]}


def forget_everything():
    stt_models._CACHE.clear()
    stt_models._BAD.clear()


check('tests never ask a vendor for its models', os.environ.get(stt_models.OFF_ENV) == '1')
defaults_now = (stt.STT_MODEL_MAC_DINH, stt.OPENAI_STT_MODEL, stt.GEMINI_STT_MODEL)
check(
    'the starting points are the models Naota used before',
    defaults_now == ('whisper-large-v3', 'gpt-4o-transcribe', 'gemini-2.5-flash'),
)

# ---------------------------------------------------------------------------
# Part 1: ranking the lists each vendor publishes
# ---------------------------------------------------------------------------
groq_models = [
    listing('llama-3.3-70b-versatile', created=9),
    listing('whisper-large-v3', created=1, active=True),
    listing('whisper-large-v3-turbo', created=5, active=True),
    listing('distil-whisper-large-v3-en', created=6, active=True),
    listing('meta-llama/llama-guard-4-12b'),
]


def groq_pick(*extra):
    return stt_models.rank_groq(groq_models + list(extra))


check(
    'Groq today: full-size whisper-large-v3 over the newer turbo and the English-only distil',
    groq_pick() == 'whisper-large-v3',
    groq_pick(),
)
check(
    'Groq ships whisper-large-v4 -> picked by itself',
    groq_pick(listing('whisper-large-v4', created=20, active=True)) == 'whisper-large-v4',
)
check(
    'a v4 turbo does not push out the full-size v3 (turbo heard Vietnamese worse)',
    groq_pick(listing('whisper-large-v4-turbo', created=20)) == 'whisper-large-v3',
)
check(
    'a model Groq switched off is never picked',
    groq_pick(listing('whisper-large-v5', active=False)) == 'whisper-large-v3',
)
only_turbo = stt_models.rank_groq([listing('whisper-large-v3-turbo')])
check('only turbo left -> turbo rather than nothing', only_turbo == 'whisper-large-v3-turbo')
check(
    'no ear model in the list -> nothing, the default stays',
    stt_models.rank_groq([listing('llama-3')]) == '',
)

openai_models = [
    listing('gpt-5.1', created=30),
    listing('whisper-1', created=1),
    listing('gpt-4o-transcribe', created=10),
    listing('gpt-4o-mini-transcribe', created=11),
    listing('gpt-4o-mini-transcribe-2025-12-15', created=25),
    listing('gpt-4o-transcribe-diarize', created=26),
    listing('gpt-realtime', created=27),
    listing('gpt-4o-mini-tts', created=12),
]


def openai_pick(*extra):
    return stt_models.rank_openai(openai_models + list(extra))


check(
    'OpenAI today: gpt-4o-transcribe (full size, not mini, not diarize, not whisper-1)',
    openai_pick() == 'gpt-4o-transcribe',
    openai_pick(),
)
check(
    'OpenAI ships gpt-5-transcribe -> picked by itself',
    openai_pick(listing('gpt-5-transcribe', created=40)) == 'gpt-5-transcribe',
)
dated_snapshot = listing('gpt-4o-transcribe-2026-03-01', created=50)
check(
    'the undated alias (moved by OpenAI to its newest snapshot) beats a dated snapshot of the same model',
    openai_pick(dated_snapshot) == 'gpt-4o-transcribe',
)
check(
    'a preview transcribe model is not used',
    openai_pick(listing('gpt-6-transcribe-preview', created=60)) == 'gpt-4o-transcribe',
)
lone_whisper = stt_models.rank_openai([listing('whisper-1')])
check('only whisper-1 -> whisper-1', lone_whisper == 'whisper-1')

gemini_models = [
    gemini_row('gemini-2.5-flash'),
    gemini_row('gemini-2.5-pro'),
    gemini_row('gemini-2.5-flash-lite'),
    gemini_row('gemini-3.8-flash-preview-09-2026'),
    gemini_row('gemini-flash-latest'),
    gemini_row('gemini-2.5-flash-preview-tts'),
    gemini_row('gemini-2.0-flash-001'),
    gemini_row('text-embedding-004', method='embedContent'),
]
check(
    'Gemini today: stable 2.5 flash (preview, lite, latest alias, tts, pro left out)',
    stt_models.rank_gemini(gemini_models) == 'gemini-2.5-flash',
    stt_models.rank_gemini(gemini_models),
)
gemini_with_stable_3 = gemini_models + [
    gemini_row('gemini-3.8-flash'),
    gemini_row('gemini-3.8-flash-001'),
]
check(
    'Google makes 3.8 flash stable -> picked by itself, plain name before the -001 revision',
    stt_models.rank_gemini(gemini_with_stable_3) == 'gemini-3.8-flash',
    stt_models.rank_gemini(gemini_with_stable_3),
)
embed_only = [gemini_row('gemini-9-flash', method='embedContent')]
check(
    'a model that cannot generate content is not picked', stt_models.rank_gemini(embed_only) == ''
)

# ---------------------------------------------------------------------------
# Part 2: best() answers at once, reads the cache and obeys a pin
# ---------------------------------------------------------------------------
forget_everything()
check(
    'nothing known yet -> the default, at once',
    stt_models.best('groq', 'gsk') == 'whisper-large-v3',
)
check('no key -> the default', stt_models.best('openai', '') == 'gpt-4o-transcribe')
pinned_turbo = stt_models.best('groq', 'gsk', 'whisper-large-v3-turbo')
check('a pinned model always wins', pinned_turbo == 'whisper-large-v3-turbo')


async def background_task_count():
    stt_models.best('groq', 'gsk')
    return len(stt_models._TASKS)


check('discovery off -> no background call is started', run(background_task_count()) == 0)

vendor_lists = {
    'groq': {'data': groq_models + [listing('whisper-large-v4', created=20)]},
    'openai': {'data': openai_models + [listing('gpt-5-transcribe', created=40)]},
    'gemini': {'models': gemini_with_stable_3},
}
list_requests = []
list_status = {'code': 200}
VOICE_NOTE = b'OggS' + b'\0' * 64


def vendor_of(url):
    if 'groq' in url:
        return 'groq'
    if 'openai.com' in url:
        return 'openai'
    return 'gemini'


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._payload = body

    def json(self):
        return self._payload


class FakeClient:
    """Minimal httpx.AsyncClient double that serves the vendor model lists."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None, params=None):
        vendor = vendor_of(url)
        list_requests.append((vendor, headers or {}))
        return FakeResponse(list_status['code'], vendor_lists[vendor])


stt.httpx.AsyncClient = FakeClient
try:
    expected_picks = [
        ('groq', 'whisper-large-v4'),
        ('openai', 'gpt-5-transcribe'),
        ('gemini', 'gemini-3.8-flash'),
    ]
    for vendor, expected in expected_picks:
        vendor_key = 'key-' + vendor
        picked = run(stt_models.refresh(vendor, vendor_key))
        scored_pair = gate_log[-1] == (vendor, stt_models.DEFAULTS[vendor], expected)
        kept = stt_models.best(vendor, vendor_key) == expected
        check(
            f'{vendor}: the newest ear model is scored against the one in use, then kept',
            picked == expected and kept and scored_pair,
            (picked, gate_log[-1:]),
        )
    groq_headers = list_requests[0][1]
    gemini_headers = list_requests[2][1]
    check(
        'each vendor is asked with its own key',
        groq_headers.get('Authorization') == 'Bearer key-groq'
        and gemini_headers.get('x-goog-api-key') == 'key-gemini',
    )
    check(
        'another key of the same vendor uses the model already scored for that vendor (no second scoring)',
        stt_models.best('groq', 'other-key') == 'whisper-large-v4',
    )
    in_use = stt_models.current()
    check('current() reports the models in use', in_use.get('openai') == 'gpt-5-transcribe')

    list_status['code'] = 503
    stt_models._CACHE[('groq', stt_models._fp('key-groq'))]['next'] = 0
    picked = run(stt_models.refresh('groq', 'key-groq'))
    still_v4 = stt_models.best('groq', 'key-groq') == 'whisper-large-v4'
    check('the list is down -> the last pick stays', picked == 'whisper-large-v4' and still_v4)
    list_status['code'] = 200

    # The ears themselves: which model name leaves Naota in the request?
    models_sent = []
    canned_replies = {}
    heard_ok = {
        'text': 'Mở Facebook Ads giúp anh',
        'candidates': [{'content': {'parts': [{'text': 'Mở Facebook Ads'}]}}],
    }

    class EarClient(FakeClient):
        async def post(self, url, headers=None, data=None, files=None, json=None):
            # Groq and OpenAI carry the model in the form, Gemini in the URL path.
            model = (data or {}).get('model') or url.split('/models/')[-1].split(':')[0]
            models_sent.append(model)
            status, body = canned_replies.get(model, (200, heard_ok))
            return FakeResponse(status, body)

    def hear(ear, key, pin=''):
        return run(ear(VOICE_NOTE, 'v.ogg', key, pin, 'vi'))

    stt.httpx.AsyncClient = EarClient
    reply = hear(stt.groq_nghe, 'key-groq')
    check(
        'Groq ear sends the discovered whisper-large-v4',
        models_sent[-1:] == ['whisper-large-v4']
        and reply.get('ok')
        and reply.get('model') == 'whisper-large-v4',
        (models_sent, reply),
    )
    hear(stt.openai_nghe, 'key-openai')
    last_sent = models_sent[-1:]
    check(
        'OpenAI ear sends the discovered gpt-5-transcribe',
        last_sent == ['gpt-5-transcribe'],
        models_sent,
    )
    hear(stt.gemini_nghe, 'key-gemini')
    last_sent = models_sent[-1:]
    check(
        'Gemini ear sends the discovered gemini-3.8-flash',
        last_sent == ['gemini-3.8-flash'],
        models_sent,
    )
    hear(stt.groq_nghe, 'key-groq', pin='whisper-large-v3-turbo')
    check(
        "the owner's pin (voice.stt_model) is sent as is",
        models_sent[-1:] == ['whisper-large-v3-turbo'],
        models_sent,
    )

    # The vendor rejects the newcomer.
    models_sent.clear()
    canned_replies['whisper-large-v4'] = (
        400,
        {'error': {'message': 'model does not support this request'}},
    )
    reply = hear(stt.groq_nghe, 'key-groq')
    check(
        'refused new model -> the same sentence is heard by the default',
        models_sent == ['whisper-large-v4', 'whisper-large-v3']
        and reply.get('ok')
        and reply.get('model') == 'whisper-large-v3',
        (models_sent, reply),
    )
    back_to_default = stt_models.best('groq', 'key-groq') == 'whisper-large-v3'
    check(
        '... and the new model is left aside for a day',
        back_to_default and stt_models.is_bad('groq', 'whisper-large-v4'),
    )
    models_sent.clear()
    hear(stt.groq_nghe, 'key-groq')
    check(
        'next sentence goes straight to the default, no wasted call',
        models_sent == ['whisper-large-v3'],
        models_sent,
    )

    models_sent.clear()
    vendor_down = (500, {'error': {'message': 'down'}})
    canned_replies['gpt-5-transcribe'] = vendor_down
    canned_replies['gpt-4o-transcribe'] = vendor_down
    reply = hear(stt.openai_nghe, 'key-openai')
    check(
        'vendor down for every model -> not blamed on the new model, the next ear takes over',
        not reply.get('ok')
        and reply.get('ly_do') == 'loi'
        and not stt_models.is_bad('openai', 'gpt-5-transcribe'),
        (models_sent, reply),
    )
    models_sent.clear()
    canned_replies['whisper-large-v3-turbo'] = (400, {'error': {'message': 'bad'}})
    hear(stt.groq_nghe, 'key-groq', pin='whisper-large-v3-turbo')
    check(
        "a pinned model that fails is not swapped behind the owner's back",
        models_sent == ['whisper-large-v3-turbo'],
        models_sent,
    )
finally:
    stt.httpx.AsyncClient = original_client
    forget_everything()

# ---------------------------------------------------------------------------
# Part 3: stt_gate only lets a newcomer in when it scores no worse
# ---------------------------------------------------------------------------
baseline = {'wer': 0.10, 'terms': 20, 'terms_total': 22, 'answered': 13, 'clips': 13}


def judge_candidate(**changes):
    return stt_gate.verdict(baseline, dict(baseline, **changes))


check('not worse (equal) -> the newer model wins', judge_candidate() == (True, 'not_worse'))
check('a little noise in WER is tolerated', judge_candidate(wer=0.11)[0] is True)
check(
    'clearly more word errors -> keep the model in use',
    judge_candidate(wer=0.18) == (False, 'more_word_errors'),
)
check('two more command terms lost -> keep', judge_candidate(terms=18) == (False, 'fewer_terms'))
check(
    'the new model fails on several clips -> keep',
    judge_candidate(answered=9) == (False, 'candidate_fails'),
)
retired_score = dict(baseline, answered=0, wer=1.0)
check(
    'the model in use no longer answers (retired) -> the working one wins',
    stt_gate.verdict(retired_score, baseline) == (True, 'current_fails'),
)

# Scoring on real sentences: a model tuned for English that translates the terms must lose.
gate_clips = []
for sentence in stt_gate.SENTENCES:
    clip_id = sentence[0]
    gate_clips.append(
        {
            'id': clip_id,
            'text': sentence[2],
            'terms': sentence[3],
            'data': b'x',
            'name': clip_id + '.mp3',
        }
    )
transcripts_by_model = {}


async def scripted_transcribe(vendor, data, name, key, model, lang=None):
    """Return the reference text unless the model has its own scripted mistakes."""
    clip_id = name.split('.')[0]
    reference = next(clip['text'] for clip in gate_clips if clip['id'] == clip_id)
    script = transcripts_by_model.get(model, {})
    if script == 'down':
        return {'ok': False, 'ly_do': 'loi'}
    return {'ok': True, 'text': script.get(clip_id, reference), 'model': model}


async def prepared_clips():
    return list(gate_clips)


original_transcribe = stt.transcribe_with
original_gaps = dict(stt_gate.GAP_S)
stt.transcribe_with = scripted_transcribe
stt_gate.GAP_S.update({'groq': 0, 'openai': 0, 'gemini': 0})
stt_gate.clips = prepared_clips
stt_gate.compare = original_compare
try:
    transcripts_by_model['new-en'] = {
        'm1': 'Mở bảng điều khiển quảng cáo Facebook rồi báo cáo lợi nhuận tuần này',
        'm3': 'Naota ơi kiểm tra hàng tồn kho của sản phẩm bulong',
        'm4': 'Tạo một quy trình mới tên là báo cáo hằng ngày',
        'm10': 'Tăng ngân sách của chiến dịch tiếp thị lại lên hai triệu',
    }
    score = run(stt_gate.compare('groq', 'k', 'whisper-large-v3', 'new-en'))
    check(
        'a new model that translates the English terms into Vietnamese loses the score',
        score['ok'] is False and score['candidate']['terms'] < score['current']['terms'],
        score,
    )
    transcripts_by_model['new-good'] = {}
    transcripts_by_model['whisper-large-v3'] = {'m5': 'Kết nối MC của Pancake bót'}
    score = run(stt_gate.compare('groq', 'k', 'whisper-large-v3', 'new-good'))
    check(
        'a new model that hears the terms the old one missed wins',
        score['ok'] is True and score['candidate']['wer'] < score['current']['wer'],
        score,
    )
    transcripts_by_model['retired'] = 'down'
    score = run(stt_gate.compare('groq', 'k', 'retired', 'new-good'))
    check(
        'the model in use answers nothing any more -> the new one wins',
        score['ok'] is True and score['reason'] == 'current_fails',
        score,
    )

    # Clips are spoken once by the Edge voice, then reused from the state folder.
    stt_gate.clips = original_clips
    voices_used = []

    async def recording_tts(text, voice):
        voices_used.append(voice)
        return b'ID3' + b'\0' * 2000

    stt_gate._tts = recording_tts
    made = run(stt_gate.clips())
    english_voices = voices_used.count(stt_gate.EN_VOICE)
    check(
        'every sentence becomes a clip, English ones read by an English voice',
        len(made) == len(stt_gate.SENTENCES) and english_voices == 2,
        (len(made), voices_used[:3]),
    )
    first_clip = state_dir / 'stt_gate' / 'm1.mp3'
    check('the clips are kept in the state folder', first_clip.is_file())
    voices_used.clear()
    run(stt_gate.clips())
    check('the second time nothing is synthesised again', voices_used == [])

    owner_dir = state_dir / 'stt_bench' / 'real'
    owner_dir.mkdir(parents=True, exist_ok=True)
    (owner_dir / 'anh.ogg').write_bytes(b'OggS' + b'\0' * 100)
    refs = '# file\tsentence\tterms\nanh.ogg\tMở Zalo OA cho anh\tZalo OA\n'
    (owner_dir / 'refs.tsv').write_text(refs, encoding='utf-8')
    made = run(stt_gate.clips())
    check(
        "the owner's own recordings (stt_bench/real/refs.tsv) join the set",
        any(clip['id'] == 'real:anh.ogg' and clip['terms'] == ('Zalo OA',) for clip in made),
        [clip['id'] for clip in made][-2:],
    )

    for spoken in (state_dir / 'stt_gate').glob('*.mp3'):
        spoken.unlink()

    async def offline_tts(text, voice):
        raise OSError('no network')

    stt_gate._tts = offline_tts
    no_clips = run(stt_gate.clips()) == []
    check(
        'no Edge voice reachable -> no clips, nothing is decided',
        no_clips and run(stt_gate.compare('groq', 'k', 'a', 'b'))['ok'] is None,
    )
finally:
    stt.transcribe_with = original_transcribe
    stt_gate.clips = original_clips
    stt_gate._tts = original_tts
    stt_gate.GAP_S.clear()
    stt_gate.GAP_S.update(original_gaps)

# refresh() now goes through the (stubbed) score.
stt_gate.compare = stub_compare
stt_models._CACHE.clear()
stt_models._VERDICTS.clear()
stt_models._LOADED[0] = False
verdicts_file.unlink(missing_ok=True)  # left over from part 2
groq_list = {'data': [listing('whisper-large-v3'), listing('whisper-large-v4')]}


class ListClient(FakeClient):
    async def get(self, url, headers=None, params=None):
        return FakeResponse(200, groq_list)


def start_over(drop_file=True):
    stt_models._VERDICTS.clear()
    if drop_file:
        verdicts_file.unlink()
    stt_models._CACHE.clear()


stt.httpx.AsyncClient = ListClient
try:
    gate_answer.update(ok=False, reason='more_word_errors')
    gate_log.clear()
    picked = run(stt_models.refresh('groq', 'kg'))
    check(
        'new model scored worse -> the model in use stays',
        picked == 'whisper-large-v3'
        and stt_models.best('groq', 'kg') == 'whisper-large-v3'
        and len(gate_log) == 1,
    )
    groq_record = json.loads(verdicts_file.read_text(encoding='utf-8'))['groq']
    check(
        '... the verdict is written down with its reason',
        'whisper-large-v4' in groq_record['rejected']
        and groq_record['last']['result'] == 'keep'
        and groq_record['last']['reason'] == 'more_word_errors',
        groq_record,
    )
    stt_models._CACHE.clear()
    run(stt_models.refresh('groq', 'kg'))
    check('the model that lost is not scored again (a month)', len(gate_log) == 1, gate_log)

    start_over()
    gate_answer.update(ok=True, reason='not_worse')
    picked = run(stt_models.refresh('groq', 'kg'))
    check('new model not worse -> switched', picked == 'whisper-large-v4')
    start_over(drop_file=False)
    stt_models._LOADED[0] = False
    from_disk = stt_models.best('groq', 'kg') == 'whisper-large-v4'
    check(
        'after a restart the scored model is used at once, read from disk',
        from_disk and stt_models.accepted('groq') == 'whisper-large-v4',
    )
    gate_log.clear()
    run(stt_models.refresh('groq', 'kg'))
    check('... and the same model is not scored again', gate_log == [])

    start_over()
    gate_answer.update(ok=None, reason='no_clips')
    picked = run(stt_models.refresh('groq', 'kg'))
    slot = stt_models._CACHE[('groq', stt_models._fp('kg'))]
    retry_soon = slot['next'] - stt_models.time.time() <= stt_models.GATE_RETRY + 5
    check(
        'nothing could be measured -> the model in use stays, scored again in an hour',
        picked == 'whisper-large-v3' and retry_soon,
    )
    groq_list['data'] = [listing('whisper-large-v4')]
    stt_models._CACHE.clear()
    picked = run(stt_models.refresh('groq', 'kg'))
    check(
        'nothing measured but the vendor dropped the model in use -> the listed one is taken',
        picked == 'whisper-large-v4' and stt_models.accepted('groq') == 'whisper-large-v4',
    )
finally:
    stt.httpx.AsyncClient = original_client
    stt_models._CACHE.clear()
    stt_models._VERDICTS.clear()

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - stt_models')
