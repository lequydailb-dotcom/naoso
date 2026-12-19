"""Tiến trình Whisper chạy không cần mạng. `server/local_stt.py` chạy nó thành tiến trình riêng; server
không bao giờ import file này.

Cố ý nằm ở thư mục riêng: Python đặt thư mục của script lên đầu `sys.path`, mà `server/` có những
module trùng tên với thư viện faster-whisper cần. Ở đây hàng xóm duy nhất là chính file này.

Hai chế độ; dòng stdout CUỐI CÙNG là kết quả JSON (lúc cài còn in thêm vài dòng tiến độ chữ thường):
  --install   cài faster-whisper bằng pip vào --lib, rồi tải --model về --model-dir
  <audio>     chép lời một file âm thanh bằng model đã tải"""

import argparse
import json
import os
import subprocess
import sys

PACKAGE = 'faster-whisper>=1.1,<2'


def say(**fields):
    """In một dòng JSON, thứ nơi gọi đọc làm kết quả."""
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def _progress(line: str) -> None:
    print(line, flush=True)


def load(lib, model, model_dir, threads=0):
    sys.path.insert(0, lib)
    from faster_whisper import WhisperModel

    return WhisperModel(
        model,
        device='cpu',
        compute_type='int8',
        download_root=model_dir,
        cpu_threads=threads or 0,
    )


def _pip_install(lib: str) -> int:
    command = [sys.executable, '-m', 'pip', 'install', '--no-cache-dir']
    command += ['--disable-pip-version-check', '--upgrade', '--target', lib, PACKAGE]
    return subprocess.call(command)


def install(lib, model, model_dir):
    for folder in (lib, model_dir):
        os.makedirs(folder, exist_ok=True)
    _progress(f'Installing {PACKAGE} ...')
    exit_code = _pip_install(lib)
    if exit_code != 0:
        say(ok=False, error=f'pip exited with code {exit_code}')
        return 1
    _progress(f'Downloading the Whisper model {model} ...')
    load(lib, model, model_dir)
    say(ok=True)
    return 0


def _lower_priority() -> None:
    """Nhường server Naota, để đoạn ghi âm dài không bắt dashboard hay /health phải chờ."""
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass


def transcribe(lib, model, model_dir, path, lang, threads):
    _lower_priority()
    whisper = load(lib, model, model_dir, threads)
    segments, info = whisper.transcribe(path, language=lang or None, vad_filter=True, beam_size=5)
    pieces = [segment.text.strip() for segment in segments if segment.text]
    say(
        ok=True,
        text=' '.join(piece for piece in pieces if piece),
        language=getattr(info, 'language', '') or '',
    )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    for flag in ('--lib', '--model', '--model-dir'):
        parser.add_argument(flag, required=True)
    parser.add_argument('--install', action='store_true')
    parser.add_argument('--lang', default='')
    parser.add_argument('--threads', type=int, default=0)
    parser.add_argument('audio', nargs='?')
    return parser


def main(argv=None):
    opts = _parser().parse_args(argv)
    try:
        if opts.install:
            return install(opts.lib, opts.model, opts.model_dir)
        return transcribe(opts.lib, opts.model, opts.model_dir, opts.audio, opts.lang, opts.threads)
    except Exception as error:  # noqa: BLE001 - nơi gọi đọc dòng JSON, không đọc traceback
        say(ok=False, error=f'{type(error).__name__}: {error}'[:300])
        return 1


if __name__ == '__main__':
    sys.exit(main())
