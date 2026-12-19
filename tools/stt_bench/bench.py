"""Đo tai nghe (STT) trên câu tiếng Việt có xen tiếng Anh.

    .venv/Scripts/python tools/stt_bench/bench.py synth           # tạo 26 clip bằng giọng máy
    .venv/Scripts/python tools/stt_bench/bench.py run groq        # tai Groq nghe toàn bộ clip
    .venv/Scripts/python tools/stt_bench/bench.py score           # chấm mọi tai đã chạy, kèm mốc cơ sở

Lý do (voice-call-spec mục 2): thay tai hoặc thay model mà không đo thì chỉ là đoán. Công cụ
này chấm mọi tai trên cùng bộ câu (corpus.py) theo ba con số:
  - WER: tỉ lệ từ sai (thừa, thiếu, nhầm) sau khi bỏ dấu câu và chữ hoa; "hai"/"ba" tính là 2/3.
  - terms: số thuật ngữ nghe đúng (tên công cụ, tên người, chỉ số quảng cáo).
  - commands_full: số câu lệnh nghe đúng HẾT thuật ngữ, tức là chạy luôn được, không phải hỏi lại.

Tai Groq đi qua CHÍNH đường Naota dùng (voice_ear.transcribe_upload: mồi từ vựng, bỏ câu bịa,
sửa tên trợ lý), nên con số là thứ người dùng thật nhận, không phải số của model trơn.

Dữ liệu KHÔNG đưa lên git, nằm trong <NAOTA_STATE_DIR>/stt_bench/:
  wav/<uid>.wav            clip tạo bằng Edge TTS
  results/<tai>.jsonl      một dòng một clip: {"uid", "text", "seconds"}
  real/refs.tsv            (không bắt buộc) giọng thật: "tên file<TAB>câu đúng<TAB>thuật ngữ|thuật ngữ"
Muốn để dữ liệu chỗ khác thì đặt STT_BENCH_DIR. Cần key Groq thì cho NAOTA_STATE_DIR trỏ vào
thư mục chứa settings.json thật, ví dụ
    set NAOTA_STATE_DIR=D:\\Project\\naota\\server
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for _extra in (ROOT / 'server', HERE):
    sys.path.insert(0, str(_extra))

import corpus  # noqa: E402

VI_VOICE = 'vi-VN-HoaiMyNeural'
EN_VOICE = 'en-US-AriaNeural'
BASELINE = HERE / 'baseline_2026-10-01.json'
NUM = {'hai': '2', 'ba': '3'}
GROQ_GAP_S = 3.1
_PUNCTUATION = re.compile(r'[^\w\s]', re.U)
# Trim the silence at both ends of a segment, then leave a short gap before the next one.
_SEGMENT_FILTER = ','.join(
    (
        'aresample=16000',
        'aformat=channel_layouts=mono',
        'silenceremove=start_periods=1:start_threshold=-45dB',
        'areverse',
        'silenceremove=start_periods=1:start_threshold=-45dB',
        'areverse',
        'apad=pad_dur=0.12',
    )
)
# Three seconds of silence before speech and two after, like a real mic opened ahead of talking.
_LEAD_AND_TAIL = 'adelay=3000,apad=pad_dur=2'


def data_dir() -> Path:
    import config

    # STT_BENCH_DIR keeps the bench data outside the state folder (for example to read the key
    # from a real settings.json without writing clips next to it).
    override = os.environ.get('STT_BENCH_DIR')
    folder = Path(override or Path(config.STATE_DIR) / 'stt_bench')
    folder.mkdir(parents=True, exist_ok=True)
    return folder


# Scoring.


def norm(text, ref=False) -> list[str]:
    """Lower-cased words without punctuation; for a reference, spoken numbers become digits."""
    folded = unicodedata.normalize('NFC', str(text or '').lower())
    words = _PUNCTUATION.sub(' ', folded).replace('_', ' ').split()
    if not ref:
        return words
    return [NUM.get(word, word) for word in words]


def edit_distance(reference: list, heard: list) -> int:
    """Word-level Levenshtein distance, one row at a time."""
    row = list(range(len(heard) + 1))
    for i, left in enumerate(reference, 1):
        above = row[:]
        row[0] = i
        for j, right in enumerate(heard, 1):
            row[j] = min(above[j] + 1, row[j - 1] + 1, above[j - 1] + (left != right))
    return row[-1]


def has_term(heard: list, term) -> bool:
    """The term heard as consecutive words, or at least with its letters run together."""
    wanted = norm(term)
    size = len(wanted)
    windows = (heard[start : start + size] for start in range(len(heard) - size + 1))
    return any(window == wanted for window in windows) or ''.join(wanted) in ''.join(heard)


def score(rows) -> dict:
    """[{"ref", "hyp", "terms"}] -> {"WER", "terms", "commands_full"}."""
    wrong = words = heard = asked = complete = commands = 0
    for row in rows:
        reference = norm(row['ref'], True)
        heard_words = norm(row['hyp'])
        wrong += edit_distance(reference, heard_words)
        words += len(reference)
        if row['terms']:
            found = [has_term(heard_words, term) for term in row['terms']]
            heard += sum(found)
            asked += len(found)
            commands += 1
            complete += all(found)
    return {
        'WER': round(wrong / words, 3) if words else None,
        'terms': f'{heard}/{asked}' if asked else '-',
        'commands_full': f'{complete}/{commands}' if commands else '-',
    }


# Making the clips.


def _run_ffmpeg(args) -> None:
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', *args], check=True)


async def _speak(text: str, voice: str, target: Path) -> None:
    """Edge TTS into `target`, skipped when that file is already there."""
    if target.exists():
        return
    from edge_tts import Communicate

    await Communicate(text, voice).save(str(target))


async def _whole_sentence(clip: dict, mp3_dir: Path, wav: Path) -> None:
    """Variant a: the whole sentence read by one voice."""
    mp3 = mp3_dir / f'{clip["uid"]}.mp3'
    voice = EN_VOICE if clip['kind'] == 'pure_en' else VI_VOICE
    await _speak(clip['text'], voice, mp3)
    _run_ffmpeg(['-i', str(mp3), '-ac', '1', '-ar', '16000', '-af', _LEAD_AND_TAIL, str(wav)])


async def _stitched(clip: dict, mp3_dir: Path, wav: Path) -> None:
    """Variant b: each segment in the voice of its language, trimmed and joined."""
    pieces = []
    for index, (lang, text) in enumerate(clip['seg']):
        piece = mp3_dir / f'{clip["uid"]}_{index}.mp3'
        await _speak(text, VI_VOICE if lang == 'v' else EN_VOICE, piece)
        pieces.append(piece)
    inputs = [arg for piece in pieces for arg in ('-i', str(piece))]
    count = len(pieces)
    graph = ''.join(f'[{i}:a]{_SEGMENT_FILTER}[a{i}];' for i in range(count))
    graph += ''.join(f'[a{i}]' for i in range(count))
    graph += f'concat=n={count}:v=0:a=1,{_LEAD_AND_TAIL}[o]'
    _run_ffmpeg(
        inputs + ['-filter_complex', graph, '-map', '[o]', '-ar', '16000', '-ac', '1', str(wav)]
    )


async def synth() -> None:
    """26 clips, 16 kHz mono, with 3 s of silence before and 2 s after (as a real mic)."""
    base = data_dir()
    wav_dir = base / 'wav'
    mp3_dir = base / 'mp3'
    for folder in (wav_dir, mp3_dir):
        folder.mkdir(exist_ok=True)
    pending = [(clip, wav_dir / f'{clip["uid"]}.wav') for clip in corpus.clips()]
    for clip, wav in pending:
        if not wav.exists():
            make = _whole_sentence if clip['variant'] == 'a' else _stitched
            await make(clip, mp3_dir, wav)
    print(f'{len(list(wav_dir.glob("*.wav")))} clip trong {wav_dir}')


# Running an ear.


def _real_clip(folder: Path, line: str):
    """One refs.tsv line as a clip, or None for a comment or an incomplete line."""
    columns = line.split('\t')
    if len(columns) < 2 or not columns[0].strip() or line.startswith('#'):
        return None
    name = columns[0].strip()
    listed = columns[2] if len(columns) > 2 else ''
    return {
        'uid': 'real:' + name,
        'kind': 'real',
        'variant': '',
        'text': columns[1].strip(),
        'terms': [term.strip() for term in listed.split('|') if term.strip()],
        'path': folder / name,
    }


def _recorded_clips(base: Path) -> list:
    """The owner's own recordings listed in real/refs.tsv, if any."""
    refs = base / 'real' / 'refs.tsv'
    if not refs.exists():
        return []
    folder = refs.parent
    parsed = (_real_clip(folder, line) for line in refs.read_text(encoding='utf-8').splitlines())
    return [clip for clip in parsed if clip is not None]


async def _listen(clip: dict, settings: dict, transcribe, sink) -> None:
    """Have the ear transcribe one clip and append its result line."""
    audio = clip['path']
    # Groq's free tier allows 20 calls a minute; without spacing, the second half comes back empty.
    await asyncio.sleep(GROQ_GAP_S)
    started = time.perf_counter()
    # "vi-VN" as the dashboard default; an empty draft measures the ear alone, with no draft check.
    reply = await transcribe(settings, audio.read_bytes(), audio.name, 'vi-VN', '')
    elapsed = time.perf_counter() - started
    ok = reply.get('ok')
    text = reply.get('text', '') if ok else ''
    entry = {
        'uid': clip['uid'],
        'text': text,
        'seconds': round(elapsed, 2),
        'error': '' if ok else reply.get('ly_do', ''),
    }
    sink.write(json.dumps(entry, ensure_ascii=False) + '\n')
    print(f'{clip["uid"]:8s} {elapsed:4.1f}s  {text}')


async def run_groq() -> None:
    import config
    from voice_ear import transcribe_upload

    settings = config.read_settings()
    if not (settings.get('model') or {}).get('groq_api_key'):
        raise SystemExit(
            'Chưa có key Groq trong settings.json. '
            'Đặt NAOTA_STATE_DIR tới thư mục có settings.json thật.'
        )
    base = data_dir()
    synthetic = [dict(clip, path=base / 'wav' / f'{clip["uid"]}.wav') for clip in corpus.clips()]
    targets = synthetic + _recorded_clips(base)
    out_path = base / 'results' / 'groq.jsonl'
    (base / 'results').mkdir(exist_ok=True)
    with out_path.open('w', encoding='utf-8') as sink:
        for clip in targets:
            audio = clip['path']
            if audio.exists():
                await _listen(clip, settings, transcribe_upload, sink)
            else:
                print('thiếu', audio, '- chạy synth trước')
    print('ghi', out_path)


# The score table.


def _ear_from_file(path: Path) -> dict:
    texts = {}
    seconds = []
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        texts[entry['uid']] = entry.get('text', '')
        if entry.get('seconds') is not None:
            seconds.append(entry['seconds'])
    return {'texts': texts, 'seconds': seconds}


def _baseline_ears() -> dict:
    if not BASELINE.exists():
        return {}
    recorded = json.loads(BASELINE.read_text(encoding='utf-8'))['ears']
    return {
        f'{name} (mốc cơ sở)': {'texts': texts, 'seconds': []} for name, texts in recorded.items()
    }


def _collect_ears(base: Path) -> dict:
    collected = _baseline_ears()
    results = base / 'results'
    files = sorted(results.glob('*.jsonl')) if results.exists() else []
    collected.update((path.stem, _ear_from_file(path)) for path in files)
    return collected


def _is_mixed(variant: str):
    return lambda clip: clip['kind'] == 'mixed' and clip['variant'] == variant


def _of_kind(kind: str):
    return lambda clip: clip['kind'] == kind


_GROUPS = (
    ('Câu pha, giọng Việt đọc tiếng Anh (a)', _is_mixed('a')),
    ('Câu pha, tiếng Anh bản xứ (b)', _is_mixed('b')),
    ('Câu pha, tất cả', _of_kind('mixed')),
    ('Tiếng Việt thuần', _of_kind('pure_vi')),
    ('Tiếng Anh thuần', _of_kind('pure_en')),
    ('Giọng thật', _of_kind('real')),
)


def _rows_for(members: list, heard: dict) -> list:
    return [
        {'ref': clip['text'], 'hyp': heard[clip['uid']], 'terms': clip['terms']}
        for clip in members
        if clip['uid'] in heard
    ]


def report() -> None:
    base = data_dir()
    every_clip = corpus.clips() + _recorded_clips(base)
    ears = _collect_ears(base)
    for title, belongs in _GROUPS:
        members = [clip for clip in every_clip if belongs(clip)]
        if not members:
            continue
        print(f'\n== {title} (n={len(members)})')
        for name in ears:
            rows = _rows_for(members, ears[name]['texts'])
            if rows:
                print(f'   {name:28s} {score(rows)}  ({len(rows)} clip)')
    for name, timings in ((name, sorted(ear['seconds'])) for name, ear in ears.items()):
        if not timings:
            continue
        median, slowest = timings[len(timings) // 2], timings[-1]
        print(f'\n{name}: thời gian mỗi câu trung vị {median:.2f}s, chậm nhất {slowest:.2f}s')


def main(argv) -> None:
    command = argv[1] if len(argv) > 1 else 'score'
    key = (command, argv[2] if len(argv) > 2 else '') if command == 'run' else (command,)
    actions = {
        ('synth',): lambda: asyncio.run(synth()),
        ('run', 'groq'): lambda: asyncio.run(run_groq()),
        ('score',): report,
    }
    actions.get(key, lambda: print(__doc__))()


if __name__ == '__main__':
    os.environ.setdefault('PYTHONUTF8', '1')
    main(sys.argv)
