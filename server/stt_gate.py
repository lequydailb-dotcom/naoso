"""Decide whether a vendor's newer speech-to-text model may replace the one Naota uses now.

The owner asked for a lean self-check. stt_models spots a vendor's newest ear model by its name,
but newer is not always better: the real danger is a model tuned for English that hears a
Vietnamese sentence sprinkled with English words worse than the old one. So both models listen to
the same small set of clips, and the newcomer is taken only if it is not worse.

When it runs: only after a vendor lists a model Naota has never judged (a few times a year per
vendor), never on a timer, and only between two models of the SAME vendor. Which vendor is tried
first remains the owner's rule (the main brain's vendor first, see voice_ear.order).

The clips: the sentences of tools/stt_bench/corpus.py (Vietnamese, English, and Vietnamese with
English terms, each read in full by a Vietnamese voice the way people here say them), synthesised
once with the free Edge voices Naota already speaks with and cached in <STATE_DIR>/stt_gate/.
Real recordings listed in <STATE_DIR>/stt_bench/real/refs.tsv (bench format: file, exact sentence,
terms joined by "|", separated by tabs) join the set with the same weight.

Scoring matches tools/stt_bench: word error rate after lowercasing and removing punctuation, plus
how many of the terms a command needs ("Facebook ads", "ROAS", "John Smith") survived. Cost per
model is roughly one minute of audio, a few cents on a paid key.
"""

from __future__ import annotations

import asyncio
import re
import sys
import unicodedata
from pathlib import Path

VI_VOICE = 'vi-VN-HoaiMyNeural'
EN_VOICE = 'en-US-AriaNeural'
# Language hint passed to both models alike; most voice notes carry Vietnamese.
LANG_HINT = 'vi'

# (id, sentence, terms that must survive for the command to work), copied from tools/stt_bench/corpus.py.
# Ids starting with "e" are English sentences and are read by the English voice.
_CORPUS = (
    ('v2', 'Nhắc anh đi họp lúc ba giờ chiều', ()),
    ('v3', 'Doanh thu tuần này tăng so với tuần trước', ()),
    ('e1', 'Open the dashboard and show me the weekly sales report', ()),
    ('e2', 'Send an email to the customer about the new order', ()),
    (
        'm1',
        'Mở dashboard Facebook ads rồi báo cáo ROAS tuần này',
        ('dashboard', 'Facebook ads', 'ROAS'),
    ),
    ('m2', 'Gửi email cho khách hàng về đơn hàng mới', ('email',)),
    ('m3', 'Naota ơi check inventory của sản phẩm bulong', ('Naota', 'check', 'inventory')),
    ('m4', 'Tạo một workflow mới tên là daily report', ('workflow', 'daily report')),
    ('m5', 'Kết nối MCP của Pancake POS', ('MCP', 'Pancake POS')),
    ('m6', 'Đặt reminder họp team lúc ba giờ chiều', ('reminder', 'team')),
    ('m8', 'Sync dữ liệu sang Google Sheets', ('Sync', 'Google Sheets')),
    ('m9', 'Nhắn tin cho John Smith về deadline của dự án', ('John Smith', 'deadline')),
    (
        'm10',
        'Tăng budget của campaign remarketing lên hai triệu',
        ('budget', 'campaign', 'remarketing'),
    ),
)

# (id, Edge voice, sentence, terms)
SENTENCES = tuple(
    (clip_id, EN_VOICE if clip_id.startswith('e') else VI_VOICE, sentence, terms)
    for clip_id, sentence, terms in _CORPUS
)

# Below this many clips (Edge voice unreachable) the comparison means nothing, so nothing is decided.
MIN_CLIPS = 8
# Share of clips a model must answer to count as working.
MIN_ANSWERED = 0.8
# Two runs of one model never score exactly alike; the newcomer may be this much worse in WER...
WER_MARGIN = 0.02
# ...and may lose at most this many more terms than the model in use.
TERMS_MARGIN = 1
# Pause between calls per vendor. Groq's free tier takes about 20 transcriptions a minute
# (same figure as GROQ_GAP_S in tools/stt_bench).
GAP_S = {'groq': 3.1}
_DEFAULT_GAP = 0.3
# Spoken numbers in the reference sentences, written as digits the way models usually return them.
_SPOKEN_DIGITS = {'hai': '2', 'ba': '3'}
_MIN_AUDIO_BYTES = 1000
_PUNCTUATION = re.compile(r'[^\w\s]', re.U)


# Scoring: pure functions, no I/O.


def _words(text: str, is_reference: bool = False) -> list:
    """Lowercased words without punctuation; reference sentences also get their numbers as digits."""
    cleaned = unicodedata.normalize('NFC', str(text or '').lower())
    cleaned = _PUNCTUATION.sub(' ', cleaned).replace('_', ' ')
    tokens = cleaned.split()
    if not is_reference:
        return tokens
    return [_SPOKEN_DIGITS.get(tok, tok) for tok in tokens]


def _levenshtein(left: list, right: list) -> int:
    """Word-level edit distance (insertions, deletions and substitutions all cost one)."""
    row = list(range(len(right) + 1))
    for i, word in enumerate(left, 1):
        above = row[:]
        row[0] = i
        for j, other in enumerate(right, 1):
            substitution = above[j - 1] + (word != other)
            row[j] = min(above[j] + 1, row[j - 1] + 1, substitution)
    return row[-1]


def _term_heard(heard: list, term: str) -> bool:
    """The term appears as consecutive words, or at least as the same letters run together."""
    wanted = _words(term)
    width = len(wanted)
    for start in range(len(heard) - width + 1):
        if heard[start : start + width] == wanted:
            return True
    return ''.join(wanted) in ''.join(heard)


def score(rows: list) -> dict:
    """Score transcripts.

    Each row is {"ref", "hyp", "terms"}, where hyp None means the model failed on that clip (all of
    its words then count as wrong). Returns {"wer", "terms", "terms_total", "answered", "clips"}.
    """
    errors = words = found = expected = replied = 0
    for row in rows:
        reference = _words(row['ref'], True)
        transcript = row.get('hyp')
        answered = transcript is not None
        heard = _words(transcript) if answered else []
        replied += answered
        errors += _levenshtein(reference, heard)
        words += len(reference)
        for term in row.get('terms') or ():
            expected += 1
            found += _term_heard(heard, term)
    wer = round(errors / words, 3) if words else 1.0
    return dict(wer=wer, terms=found, terms_total=expected, answered=replied, clips=len(rows))


def _answer_rate(result: dict) -> float:
    return result.get('answered', 0) / max(1, result.get('clips') or 0)


def verdict(current: dict, candidate: dict) -> tuple:
    """(switch to the candidate?, reason code).

    Being no worse is enough, so on a tie the newer model wins and Naota keeps pace with the vendor.
    """
    if _answer_rate(candidate) < MIN_ANSWERED:
        return False, 'candidate_fails'
    if _answer_rate(current) < MIN_ANSWERED:
        # The model in use stopped answering (probably retired); any working model is better.
        return True, 'current_fails'
    if candidate['wer'] > current['wer'] + WER_MARGIN:
        return False, 'more_word_errors'
    if candidate['terms'] < current['terms'] - TERMS_MARGIN:
        return False, 'fewer_terms'
    return True, 'not_worse'


# Building the clip set.


def _state_path(*parts: str) -> Path:
    import config

    return Path(config.STATE_DIR).joinpath(*parts)


def _cache_dir() -> Path:
    folder = _state_path('stt_gate')
    folder.mkdir(parents=True, exist_ok=True)
    return folder


async def _tts(text: str, voice: str) -> bytes:
    import edge_tts

    audio = bytearray()
    async for piece in edge_tts.Communicate(text, voice).stream():
        if piece.get('type') == 'audio':
            audio.extend(piece.get('data') or b'')
    return bytes(audio)


def _parse_ref_line(line: str, folder: Path):
    """One refs.tsv line as a clip dict, or None for comments, incomplete lines and missing files."""
    if line.startswith('#'):
        return None
    fields = line.split('\t')
    if len(fields) < 2:
        return None
    filename, sentence = fields[0].strip(), fields[1].strip()
    if not filename or not sentence:
        return None
    audio_file = folder / filename
    if not audio_file.is_file():
        return None
    raw_terms = fields[2] if len(fields) > 2 else ''
    terms = tuple(part.strip() for part in raw_terms.split('|') if part.strip())
    return {
        'id': f'real:{audio_file.name}',
        'text': sentence,
        'terms': terms,
        'data': audio_file.read_bytes(),
        'name': audio_file.name,
    }


def _recorded_clips() -> list:
    folder = _state_path('stt_bench', 'real')
    listing = folder / 'refs.tsv'
    try:
        text = listing.read_text(encoding='utf-8') if listing.exists() else ''
    except OSError:
        text = ''
    parsed = (_parse_ref_line(line, folder) for line in text.splitlines())
    return [clip for clip in parsed if clip is not None]


def _load_cached(path: Path) -> bytes:
    """Bytes of a clip saved earlier; b'' when it is missing or too small to be real audio."""
    try:
        if not path.is_file() or path.stat().st_size < _MIN_AUDIO_BYTES:
            return b''
        return path.read_bytes()
    except OSError:
        return b''


async def _synthetic_clip(folder: Path, clip_id: str, voice: str, sentence: str, terms):
    """One corpus clip, read from the cache or synthesised and saved; None when the audio is too short."""
    target = folder / f'{clip_id}.mp3'
    audio = await asyncio.to_thread(_load_cached, target)
    if not audio:
        audio = await _tts(sentence, voice)
        if len(audio) < _MIN_AUDIO_BYTES:
            return None
        await asyncio.to_thread(target.write_bytes, audio)
    return {'id': clip_id, 'text': sentence, 'terms': terms, 'data': audio, 'name': target.name}


async def clips() -> list:
    """All clips as [{"id", "text", "terms", "data", "name"}]: the synthetic set plus real recordings.

    Returns [] when fewer than MIN_CLIPS are available. File access runs in worker threads so the
    event loop is never blocked.
    """
    folder = await asyncio.to_thread(_cache_dir)
    collected = []
    for clip_id, voice, sentence, terms in SENTENCES:
        try:
            clip = await _synthetic_clip(folder, clip_id, voice, sentence, terms)
        except Exception as exc:  # noqa: BLE001 - losing one clip is acceptable
            detail = str(exc)[:120]
            print(f'[stt gate] clip {clip_id}: {type(exc).__name__}: {detail}', file=sys.stderr)
            continue
        if clip is not None:
            collected.append(clip)
    collected.extend(await asyncio.to_thread(_recorded_clips))
    if len(collected) < MIN_CLIPS:
        return []
    return collected


# Letting both models listen.


def _transcript_of(result: dict):
    """Text the model heard; '' when it answered but heard nothing, None when the call failed."""
    if result.get('ok'):
        return str(result.get('text') or '')
    if result.get('ly_do') == 'khong_nghe_ro':
        return ''
    return None


async def _transcribe_set(vendor: str, key: str, model: str, items: list) -> dict:
    import stt

    pause = GAP_S.get(vendor, _DEFAULT_GAP)
    rows: list = []
    for position, item in enumerate(items):
        if position > 0:
            await asyncio.sleep(pause)
        result = await stt.transcribe_with(
            vendor, item['data'], item['name'], key, model, LANG_HINT
        )
        rows.append({'ref': item['text'], 'hyp': _transcript_of(result), 'terms': item['terms']})
    return score(rows)


def _describe(model: str, result: dict) -> str:
    return f'{model} WER {result["wer"]} terms {result["terms"]}/{result["terms_total"]}'


async def compare(vendor: str, key: str, current: str, candidate: str) -> dict:
    """Run both models over the clip set.

    Returns {"ok": True | False | None, "reason", "current": score, "candidate": score}; ok is None
    when there were no clips to measure with, meaning no decision.
    """
    clip_set = await clips()
    if not clip_set:
        return {'ok': None, 'reason': 'no_clips', 'current': {}, 'candidate': {}}
    old_score = await _transcribe_set(vendor, key, current, clip_set)
    new_score = await _transcribe_set(vendor, key, candidate, clip_set)
    switch, reason = verdict(old_score, new_score)
    action = 'switch' if switch else 'keep'
    summary = f'{_describe(current, old_score)} | {_describe(candidate, new_score)}'
    print(f'[stt gate] {vendor}: {summary} -> {action} ({reason})', file=sys.stderr)
    return {'ok': switch, 'reason': reason, 'current': old_score, 'candidate': new_score}
