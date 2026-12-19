"""Tự đưa Antigravity CLI (`agy`) trên máy lên bản mới, để model mới tự có trong Naota.

Naota lấy danh sách model Antigravity thẳng từ `agy models` (`antigravity_cli.list_models`), nên một
model mới chỉ hiện khi `agy` đã lên bản biết tới nó. Chuyện từng xảy ra: Gemini 4 Argon đã ra mà
trình chọn model của Naota vẫn chưa có.

Giống Claude Code (`claude_update`), `agy` chỉ tự cập nhật khi có người mở nó ra gõ, còn Naota luôn
gọi nó chạy ngầm. Bản Docker còn tệ hơn: container cài `agy` MỘT LẦN vào thư mục người dùng trên ổ dữ
liệu (`docker/entrypoint.sh`), cái đó sống qua mọi lần đổi image và sau đó không ai cập nhật nữa.

Vì vậy mỗi ngày Naota tự chạy `agy update` một lần. Khác Claude Code, việc này chạy được cả trong
Docker vì `agy` nằm ở `~/.local/bin` của đúng user chạy Naota, ghi đè được. Tắt bằng
NAOTA_AGY_AUTO_UPDATE=0."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import antigravity_cli
import claude_update
import config as cfgmod
import localefmt

CHU_KY = 24 * 3600
_STATE_NAME = 'agy-update.json'
_OFF_VALUES = ('0', 'false', 'no', 'off')
_UPDATE_TIMEOUT_S = 300


def bat() -> bool:
    """Việc tự cập nhật mỗi ngày có đang bật không."""
    flag = os.environ.get('NAOTA_AGY_AUTO_UPDATE') or '1'
    return flag.strip().lower() not in _OFF_VALUES


def _state_path() -> Path:
    return Path(cfgmod.STATE_DIR) / _STATE_NAME


def doc_trang_thai() -> dict:
    try:
        saved = json.loads(_state_path().read_text(encoding='utf-8'))
    except Exception:
        return {}
    return saved or {}


def _save_state(state: dict) -> None:
    target = _state_path()
    body = json.dumps(state, ensure_ascii=False, indent=2)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding='utf-8', newline='\n')
    except Exception:
        pass


def den_han(now: float | None = None) -> bool:
    """Đã qua đủ một chu kỳ từ lần THỬ gần nhất chưa (thử hỏng cũng tính, để khỏi thử dồn dập)."""
    moment = time.time() if now is None else now
    last_try = float(doc_trang_thai().get('ts') or 0)
    return moment - last_try >= CHU_KY


def _run_update(cli: str) -> tuple:
    """(mã thoát, chữ CLI in ra) của `agy update`; mã -1 khi không chạy nổi hay quá giờ."""
    try:
        done = claude_update._chay([cli, 'update'], _UPDATE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return -1, localefmt.chu('quá 5 phút chưa xong', 'not done after 5 minutes')
    except Exception as error:
        return -1, f'{type(error).__name__}: {error}'
    printed = (done.stdout or '') + (done.stderr or '')
    return done.returncode, printed.strip()


def _last_line(output: str) -> str:
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines:
        return localefmt.chu('không rõ lỗi', 'unknown error')
    return lines[-1]


def cap_nhat(ly_do: str = 'tay') -> dict:
    """Chạy `agy update`. Không bao giờ ném lỗi: hỏng gì cũng trả về trong khoá `error`.

    `doi` nghĩa là phiên bản thật sự đã đổi, tức nơi gọi nên đọc lại danh sách model."""
    started = time.time()
    cli = antigravity_cli.find_antigravity_cli()
    if not cli:
        missing = localefmt.chu(
            'Chưa thấy Antigravity CLI trên máy.', 'Antigravity CLI was not found on this machine.'
        )
        return {'ok': False, 'error': missing}
    old_version = claude_update.phien_ban(cli)
    code, output = _run_update(cli)
    new_version = claude_update.phien_ban(cli) or old_version
    result = {
        'ok': code == 0,
        'truoc': old_version,
        'sau': new_version,
        'doi': bool(new_version and new_version != old_version),
        'ts': started,
        'ly_do': ly_do,
    }
    if code != 0:
        result['error'] = _last_line(output)[:300]
    _save_state(result)
    return result
