"""Speech to text that never leaves the machine: Whisper running locally, no API key needed.

This is the last ear in the chain. When the keyed ears in `stt.py` (Groq, OpenAI, Gemini) are
missing or failing, it still hears voice messages and the talking in customers' videos. It ships
as an OPTIONAL tool (a card on the Tools page, see `optional_tools`): the library weighs about
450MB and the model roughly 500MB more, so nothing is fetched until the owner clicks Install.
Both live under STATE_DIR, which survives updates and Docker rebuilds.

The work happens in a child process (`offline_ear/worker.py`) running faster-whisper
(CTranslate2, int8 on the CPU). The library sits on its own path and the server never imports
it, so its numpy, onnxruntime and huggingface pins cannot fight the server's, its memory is freed
when the process ends, and a hung run can be killed. `_ONE` allows a single run at a time; two in
parallel would starve the server on a small VPS.

Worth telling the owner (the card says it too): a 30 second clip needs roughly 5 to 30 seconds
depending on the CPU, and the "small" model understands Vietnamese worse than Groq's large
Whisper. Set `NAOTA_LOCAL_STT_MODEL` (base, small, medium, large-v3-turbo) to fit the machine.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sys
import uuid
from pathlib import Path

import localefmt
import winproc
from config import STATE_DIR

ROOT = STATE_DIR / 'local-ear'
LIB_DIR = ROOT / 'lib'
MODEL_DIR = ROOT / 'models'
TMP_DIR = ROOT / 'tmp'
WORKER = Path(__file__).resolve().parent / 'offline_ear' / 'worker.py'
MODEL = (os.getenv('NAOTA_LOCAL_STT_MODEL') or 'small').strip() or 'small'
# Upper bound for one transcription: a long clip on a slow CPU still has to end somewhere.
TIMEOUT = 600.0
# Upper bound for the install: around 1GB through a slow VPS connection.
INSTALL_TIMEOUT = 1800.0
SIZE_HINT = '~1 GB'
_ONE = asyncio.Lock()

# Hugging Face variables for both install and transcription. HF_HOME points into STATE_DIR since
# the home folder of the Docker user can be read-only.
_HF_ENV = {'HF_HUB_DISABLE_TELEMETRY': '1', 'PYTHONNOUSERSITE': '1', 'HF_HOME': str(ROOT / 'hf')}


def describe() -> dict:
    """Name, description and size hint for the Tools page card."""
    title = localefmt.chu('Bộ nghe offline (Whisper)', 'Offline ear (Whisper)')
    summary = localefmt.chu(
        'Nghe tin thoại và lời nói trong video khách gửi ngay trên máy này, không cần API key nào. '
        'Naota chỉ dùng khi không có gói ChatGPT hay key Groq, OpenAI, Gemini, hoặc tất cả đang lỗi. '
        'Tải về khoảng 1 GB. Máy yếu nghe chậm hơn (một video 30 giây mất vài chục giây) và nghe '
        'tiếng Việt kém hơn Groq.',
        "Hears voice messages and the speech in customers' videos on this machine, with no API key. "
        'Naota uses it only when there is no ChatGPT plan and no Groq, OpenAI or Gemini key, or all '
        'of them fail. About 1 GB to download. A weak machine hears slowly (a 30 second video can '
        'take tens of seconds) and less accurately than Groq.',
    )
    return dict(id='local_ear', ten=title, mo_ta=summary, dung_luong_uoc=SIZE_HINT)


def _library_present() -> bool:
    return (LIB_DIR / 'faster_whisper').is_dir()


def _model_present() -> bool:
    found = False
    with contextlib.suppress(OSError):
        found = any(True for _ in MODEL_DIR.rglob('model.bin'))
    return found


def installed() -> bool:
    """True when library and model are both on disk, i.e. `transcribe` can work."""
    return _library_present() and _model_present()


def _disk_usage(folder: Path) -> int:
    """Bytes of every file below `folder`; a read error stops the count where it is."""
    used = 0
    with contextlib.suppress(OSError):
        for entry in folder.rglob('*'):
            if entry.is_file():
                used += entry.stat().st_size
    return used


def _as_megabytes(size: int) -> str:
    if not size:
        return ''
    return f'{size / (1024 * 1024):.0f} MB'


def _card_state(job: dict) -> tuple[str, str]:
    """(state code, sentence) for the card, from most to least specific situation."""
    if job.get('dang_chay'):
        reason = localefmt.chu(
            'Đang tải bộ nghe về, việc này mất vài phút.',
            'Downloading the offline ear, this takes a few minutes.',
        )
        return 'dang_cai', reason
    if installed():
        return 'san_sang', localefmt.chu(f'Sẵn sàng, mô hình {MODEL}.', f'Ready, model {MODEL}.')
    if not ROOT.exists():
        reason = localefmt.chu(
            'Chưa cài. Không có key nào thì Naota chưa nghe được tin thoại.',
            'Not installed. Without a key Naota cannot hear voice messages yet.',
        )
    else:
        reason = localefmt.chu(
            'Bản tải về chưa đủ (thiếu thư viện hoặc mô hình). Bấm cài lại.',
            'The download is incomplete (library or model missing). Install again.',
        )
    return 'chua_cai', reason


def status(d: dict, job: dict) -> dict:
    """Write this tool's card fields into `d` for `optional_tools.trang_thai`, and return it."""
    state, reason = _card_state(job)
    on_disk = ROOT.exists()
    d['trang_thai'] = state
    d['ly_do'] = reason
    d['go_duoc'] = on_disk and not job.get('dang_chay')
    d['duong_dan'] = str(ROOT) if on_disk else ''
    d['dung_luong'] = _as_megabytes(_disk_usage(ROOT)) if on_disk else ''
    return d


def install_command() -> tuple:
    """(argv, cwd, env, timeout, message when Python will not start) for `optional_tools._chay_tai`."""
    ROOT.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable, '-s', str(WORKER), '--install',
        '--lib', str(LIB_DIR),
        '--model', MODEL,
        '--model-dir', str(MODEL_DIR),
    ]  # fmt: skip
    cannot_start = localefmt.chu(
        'Không chạy được Python để cài bộ nghe.', 'Python could not be run to install the ear.'
    )
    return command, str(ROOT), {**os.environ, **_HF_ENV}, INSTALL_TIMEOUT, cannot_start


def remove() -> dict:
    """Delete everything downloaded for the offline ear."""
    if not ROOT.exists():
        missing = localefmt.chu(
            'Bộ nghe offline chưa được cài.', 'The offline ear is not installed.'
        )
        return {'ok': False, 'error': missing}
    shutil.rmtree(ROOT, ignore_errors=True)
    return {'ok': True}


def _threads() -> int:
    """CPU threads for Whisper, leaving one core to the server.

    Left alone Whisper takes every core, and on a 1 or 2 vCPU VPS a single voice message used to
    starve uvicorn until /health failed. NAOTA_LOCAL_STT_THREADS, when a positive number, wins.
    """
    raw = os.environ.get('NAOTA_LOCAL_STT_THREADS') or 0
    try:
        override = int(raw)
    except ValueError:
        override = 0
    return override if override > 0 else max(1, (os.cpu_count() or 2) - 1)


def _last_json(out: str) -> dict:
    """The JSON object on the last line of `out` that holds one, or {} when there is none."""
    candidates = (row.strip() for row in reversed((out or '').splitlines()))
    for candidate in candidates:
        if candidate.startswith('{'):
            with contextlib.suppress(ValueError):
                return json.loads(candidate)
    return {}


def _failure(stt, reason: str, *detail) -> dict:
    return {'ok': False, 'ly_do': reason, 'noi_voi_naota': stt.loi_thanh_dong(*detail)}


async def _run_worker(argv: list, env: dict):
    """Run the worker under `_ONE`. Gives (stdout, stderr, exit code), or None on timeout."""
    async with _ONE:
        child = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(ROOT),
            env=env,
            **winproc.kwargs_no_window(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(child.communicate(), TIMEOUT)
        except asyncio.TimeoutError:
            child.kill()
            await child.wait()
            return None
    return stdout, stderr, child.returncode


async def transcribe(data: bytes, file_name: str = 'audio', lang: str | None = None) -> dict:
    """Contract of `stt.groq_nghe`: {"ok", "text", "model"} or {"ok": False, "ly_do", "noi_voi_naota"}."""
    import stt

    if not installed():
        return _failure(stt, 'thieu_key', 'thieu_key')
    if not data:
        return _failure(stt, 'rong', 'loi', 'file rỗng')
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    extension = os.path.splitext(str(file_name or ''))[1][:8] or '.bin'
    clip = TMP_DIR / (uuid.uuid4().hex + extension)
    clip.write_bytes(data)
    env = {**os.environ, **_HF_ENV, 'HF_HUB_OFFLINE': '1'}
    argv = [
        sys.executable, '-s', str(WORKER),
        '--lib', str(LIB_DIR),
        '--model', MODEL,
        '--model-dir', str(MODEL_DIR),
        '--lang', str(lang or ''),
        '--threads', str(_threads()),
        str(clip),
    ]  # fmt: skip
    try:
        finished = await _run_worker(argv, env)
        if finished is None:
            return _failure(stt, 'loi', 'loi', 'bộ nghe offline chạy quá lâu')
        stdout, stderr, exit_code = finished
        answer = _last_json(stdout.decode('utf-8', 'replace'))
        if not answer.get('ok'):
            cause = answer.get('error') or stderr.decode('utf-8', 'replace')[-200:]
            cause = str(cause or f'mã {exit_code}')
            print(f'[stt local] {cause}', file=sys.stderr)
            return _failure(stt, 'loi', 'loi', cause[:200])
        heard = stt.loc_ao_giac(str(answer.get('text') or '').strip())
        if heard:
            return {'ok': True, 'text': heard, 'model': f'whisper-{MODEL} (offline)'}
        return _failure(stt, 'khong_nghe_ro', 'khong_nghe_ro')
    except Exception as exc:  # noqa: BLE001 - a failing ear must never cost the message
        print(f'[stt local] {type(exc).__name__}: {exc}', file=sys.stderr)
        return _failure(stt, 'loi', 'loi', type(exc).__name__)
    finally:
        clip.unlink(missing_ok=True)
