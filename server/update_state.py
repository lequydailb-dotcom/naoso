"""Phần thuần dùng chung cho việc cập nhật: so phiên bản, đọc/ghi update_state.json, quyết định có lùi
bản hay không. Không dựa vào FastAPI hay main, nên cả main.py lẫn updater.py đều import được."""

import json
import re

import config as cfgmod

STATE_DIR = cfgmod.STATE_DIR
STATE_FILE = STATE_DIR / 'update_state.json'


def ver_tuple(s):
    """'v1.2.3' thành (1, 2, 3); thiếu phần nào thì điền 0; chữ lạ thì None."""
    try:
        cleaned = (s or '').strip().lstrip('vV')
        numbers = [int(part) for part in re.split(r'[.\-]', cleaned)[:3] if part.isdigit()]
    except Exception:
        return None
    padded = numbers + [0] * (3 - len(numbers))
    return tuple(padded[:3])


def ver_newer(latest, cur) -> bool:
    """`latest` có MỚI HƠN `cur` theo semver không (tránh báo nhầm khi bản máy đi trước hay lệch định dạng)."""
    newer, current = ver_tuple(latest), ver_tuple(cur)
    if newer is None or current is None:
        return False
    return newer > current


def read_state() -> dict:
    try:
        if not STATE_FILE.exists():
            return {}
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}


def write_state(patch: dict) -> dict:
    """Gộp `patch` vào trạng thái đang có rồi ghi; trả trạng thái sau khi ghi."""
    merged = {**read_state(), **patch}
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception:
        pass
    return merged


def record_boot_version(current: str) -> dict:
    """Chạy mỗi lần khởi động: giữ last_good_version và previous_version để mọi chế độ biết "lùi về
    đâu". Vừa lên bản mới hơn thì previous là last_good cũ."""
    known_good = read_state().get('last_good_version')
    moved_up = bool(known_good) and known_good != current and ver_newer(current, known_good)
    patch = {'previous_version': known_good} if moved_up else {}
    patch['last_good_version'] = current
    return write_state(patch)


def update_outcome(health_ok: bool, current: str, old: str, target=None) -> str:
    """Kết quả sau khi thử bật bản mới; tách riêng để test được (việc hỏi health nằm ở updater)."""
    if not health_ok:
        return 'need_rollback'
    running, wanted = ver_tuple(current), ver_tuple(target)
    reached_target = bool(target and running and wanted and running >= wanted)
    if reached_target or ver_newer(current, old):
        return 'success'
    return 'version_mismatch'
