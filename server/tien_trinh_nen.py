"""Việc chạy ngầm mà engine để lại sau một lượt: Naota theo dõi, báo khi xong và làm tiếp phần còn lại.

Chuyện đã xảy ra
================
Chủ nhờ làm video. Naota đáp "đang render nền, xong mình ghép tiếng và gửi" rồi không nói gì
nữa. Video xong lúc 14:57, nhưng phải đến 16:14 chủ hỏi lại thì Naota mới biết.

Lý do: các engine có shell (Codex, Grok Build, Antigravity) hay bật một lệnh dài chạy ngầm
(`cmd &`, `nohup cmd &`) rồi kết thúc lượt. Trước đây chỉ việc Kanban, loop và nhắc hẹn mới tự
báo kết quả. Một tiến trình engine tự bật thì Naota không hay biết, nên khi nó xong chẳng có gì
gọi khung chat dậy. Câu "xong mình gửi" chỉ là lời của model.

Cách giải
=========
Engine CLI chạy với `start_new_session=True`. Mọi tiến trình con của nó, kể cả con chạy ngầm,
thuộc cùng một NHÓM tiến trình mang mã bằng pid của engine. Engine đã thoát mà nhóm còn sống
tức là còn việc chạy ngầm. Đây là điều đọc thẳng từ hệ điều hành, không phải đoán qua lời model.

  1. Engine ghi lại pid theo tag của lượt (`ghi_nhom`).
  2. Hết lượt, `nhan_nuoi_theo_tag` nhận theo dõi những nhóm còn sống.
  3. Vòng lặp nền hỏi hệ điều hành vài giây một lần. Nhóm chết hết là việc xong: gọi hàm main
     đăng ký (`dat_khi_xong`) để báo về khung chat, hòm thư, thông báo đẩy, và khi cần thì mở một
     lượt nối tiếp trong cùng phiên để làm nốt (ghép tiếng, kiểm tra, gửi file).

Lượt nối tiếp được mở khi model đã dặn bằng tool `naota_job` op=then, hoặc khi câu trả lời của
lượt trước có hứa làm tiếp (bộ bắt lời hứa trong background_status). Lời hứa nhờ vậy được giữ.

Những giới hạn biết trước
=========================
- Chỉ chạy trên POSIX. Windows không có nhóm tiến trình kiểu này, mọi hàm ở đó không làm gì.
- Tiến trình tự gọi `setsid` để ra khỏi nhóm thì không theo dõi được (hiếm với render, build).
- Không có mã thoát của tiến trình được nhận nuôi vì nó không phải con của máy chủ. Báo cáo kê
  file mới trong thư mục làm việc, là thứ người dùng thật sự cần.
- Mỗi việc chỉ được theo dõi tối đa `TRAN_THEO_DOI` giây, sau đó báo "vẫn chạy, ngừng theo dõi"
  (một dev server bị bỏ lại sẽ không bao giờ tự thoát). Lúc đó sổ ghi dấu từng tiến trình của
  nhóm (pid và thời điểm khởi động) để sau này vẫn dừng được đúng nhóm ấy (issue 2139), không
  dừng nhầm một nhóm khác tình cờ dùng lại mã nhóm cũ.
- Chuỗi lượt nối tiếp có trần `TRAN_NOI_TIEP`: một lượt nối tiếp lại bật việc nền là chuyện
  thường (render xong thì ghép tiếng), nhưng không được thành vòng lặp không dứt.

Module không import main hay FastAPI, chỉ dùng os và asyncio, để test bằng tiến trình thật.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    import config as _cfg

    _STATE_DIR = Path(_cfg.STATE_DIR)
except Exception:  # test nạp module này riêng lẻ
    _STATE_DIR = Path(os.getenv('NAOTA_STATE_DIR', str(Path(__file__).parent)))

POSIX = os.name != 'nt'

# Mấy giây hỏi hệ điều hành một lần; người dùng chờ tính bằng phút nên không cần nhanh hơn.
NHIP_GIAY = 3.0
# Thời gian theo dõi tối đa của một việc (render dài thường chỉ vài chục phút).
TRAN_THEO_DOI = 6 * 3600
# Số lượt nối tiếp tối đa trong một chuỗi.
TRAN_NOI_TIEP = 3
# Lời dặn "xong thì làm gì" chưa gắn được vào việc nào sẽ hết hạn sau ngần này giây.
TUOI_LOI_DAN = 3600
# Báo cáo kê tối đa ngần này file mới.
TRAN_FILE_MOI = 6

_LEDGER = _STATE_DIR / 'tien_trinh_nen.json'
# Một khoá chung cho mọi sổ trong bộ nhớ. Tên cũ _KHOA vẫn giữ vì nơi khác còn dùng.
_LOCK = _KHOA = threading.Lock()
# Các sổ ghi nhớ theo tag chỉ giữ ngần này tag gần nhất.
_TAG_LIMIT = 200
_DEFAULT_LABEL = 'tiến trình nền'
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# tag của lượt -> các pid engine (cũng là mã nhóm)
_NHOM_THEO_TAG: Dict[str, List[int]] = {}
# mã việc -> bản ghi của việc đó (ghi xuống _LEDGER)
_VIEC: Dict[str, dict] = {}
# chat_id -> {"text", "ts"}: lời dặn của naota_job op=then, chờ gắn vào việc
_LOI_DAN: Dict[str, dict] = {}
_on_finish: Optional[Callable[[dict], Any]] = None
_watcher: Optional[asyncio.Task] = None
# Event loop của máy chủ, nơi vòng theo dõi chạy. Việc đăng ký từ một luồng phụ (naota_terminal
# background=true chạy trong asyncio.to_thread) chuyển việc khởi động vòng về loop này.
_server_loop: Optional[asyncio.AbstractEventLoop] = None


# ---- đọc thông tin tiến trình từ hệ điều hành ----
def nhom_con_song(pgid: int) -> bool:
    """True khi nhóm còn ít nhất một tiến trình đang chạy thật.

    killpg với tín hiệu 0 chỉ hỏi chứ không gửi gì. Nhưng một tiến trình đã chết mà chưa được dọn
    (zombie, trạng thái Z) vẫn làm lời hỏi đó thành công. Thường có tiến trình số 1 dọn zombie
    (tini, systemd, launchd); một container chạy uvicorn làm PID 1 thì không, và việc đã xong sẽ bị
    tưởng là chạy mãi. Vì vậy có /proc thì xét thêm trạng thái từng thành viên.
    """
    if not POSIX or not pgid:
        return False
    try:
        os.killpg(int(pgid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # nhóm tồn tại, chỉ là của người dùng khác
    except Exception:
        return False
    if not Path('/proc').is_dir():
        return True
    members = _thanh_vien(pgid)
    if not members:
        return True
    return any(member.get('state') != 'Z' for member in members)


def _stat_fields(stat: str) -> List[str]:
    # Dòng stat có dạng "pid (comm) state ppid pgrp ...", và comm có thể chứa dấu cách lẫn ngoặc,
    # nên cắt từ dấu ")" cuối cùng.
    return stat[stat.rindex(')') + 2 :].split()


def _command_and_cwd(entry: Path, stat: str) -> tuple:
    raw = (entry / 'cmdline').read_bytes()
    command = raw.replace(b'\0', b' ').decode('utf-8', 'replace').strip()
    if not command:
        # Tiến trình vừa fork, chưa exec: cmdline còn rỗng, lấy tên trong ngoặc của stat.
        command = stat[stat.index('(') + 1 : stat.rindex(')')]
    try:
        workdir = os.readlink(str(entry / 'cwd'))
    except Exception:
        workdir = ''
    return command, workdir


def _process_dirs():
    return (entry for entry in Path('/proc').iterdir() if entry.name.isdigit())


def _thanh_vien(pgid: int) -> List[dict]:
    """Các tiến trình của nhóm, mỗi cái có pid, lệnh, thư mục làm việc. Làm hết sức có thể.

    Có /proc (Linux, cả container tối giản không có `ps`) thì đọc /proc, không thì gọi `ps`
    (macOS). Cả hai đều hỏng thì trả danh sách rỗng: phần này để mô tả cho dễ đọc, việc theo dõi
    không phụ thuộc vào nó.
    """
    members: List[dict] = []
    if Path('/proc').is_dir():
        for entry in _process_dirs():
            try:
                stat = (entry / 'stat').read_text()
                fields = _stat_fields(stat)
                if int(fields[2]) != int(pgid):
                    continue
                command, workdir = _command_and_cwd(entry, stat)
                members.append(
                    {
                        'pid': int(entry.name),
                        'cmd': command,
                        'cwd': workdir,
                        'state': fields[0],
                        'ppid': int(fields[1]),
                        'start': fields[19],
                    }
                )
            except Exception:
                continue
        return members
    try:
        listing = subprocess.run(
            ['ps', '-A', '-o', 'pid=,pgid=,command='],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_NO_WINDOW,
        )
        for row in listing.stdout.splitlines():
            columns = row.split(None, 2)
            if len(columns) < 2 or not columns[1].isdigit() or int(columns[1]) != int(pgid):
                continue
            command = columns[2] if len(columns) > 2 else ''
            members.append({'pid': int(columns[0]), 'cmd': command, 'cwd': ''})
    except Exception:
        pass
    return members


# Lớp vỏ bọc ngoài lệnh thật: shell, nohup, env, timeout, sleep.
_WRAPPER = re.compile(r'^(/\S*/)?(sh|bash|zsh|dash|nohup|env|timeout|sleep)$')


def _is_wrapper(word: str) -> bool:
    return bool(_WRAPPER.match(word))


def _unwrap_claude_shell(command: str) -> str:
    # Bash tool của Claude Code bọc lệnh ("bash -c source <snapshot> ... eval '<cmd>' ..."): lấy
    # phần <cmd>. Trong eval mỗi dấu ' được viết thành '"'"' hoặc '\'', đổi lại cho dễ đọc.
    if not _CLAUDE_SHELL.search(command):
        return command
    found = _EVAL_INNER.search(command)
    if not found or not found.group(1).strip():
        return command
    return found.group(1).strip().replace("'\"'\"'", "'").replace("'\\''", "'")


def mo_ta_lenh(members: List[dict]) -> str:
    """Một dòng dễ đọc: lệnh "thật" nhất của nhóm, bỏ qua lớp vỏ như sh hay nohup."""
    best = ''
    for member in members:
        command = _unwrap_claude_shell(str(member.get('cmd') or '').strip())
        if not command:
            continue
        if not best or (_is_wrapper(best.split()[0]) and not _is_wrapper(command.split()[0])):
            best = command
    best = re.sub(r'\s+', ' ', best)
    if len(best) > 160:
        return best[:157] + '...'
    return best


_SCRATCH_FILE = re.compile(r'\.(tmp|part|lock|log)$', re.I)


def file_moi(thu_muc: str, tu_luc: float, tran: int = TRAN_FILE_MOI) -> List[str]:
    """File ghi sau mốc `tu_luc` trong thư mục làm việc và thư mục con trực tiếp, mới nhất trước.

    Bỏ file và thư mục ẩn cùng file tạm của trình render: người dùng muốn biết video nằm ở đâu.
    """
    root = Path(str(thu_muc or ''))
    if not thu_muc or not root.is_dir():
        return []
    found = []
    try:
        candidates = list(root.iterdir())
        for sub in root.iterdir():
            if sub.is_dir() and not sub.name.startswith('.'):
                candidates.extend(sub.iterdir())
        for path in candidates:
            if path.name.startswith('.') or not path.is_file() or _SCRATCH_FILE.search(path.name):
                continue
            try:
                modified = path.stat().st_mtime
            except Exception:
                continue
            if modified >= tu_luc - 1:
                found.append((modified, str(path)))
    except Exception:
        return []
    found.sort(reverse=True)
    return [path for _, path in found[:tran]]


# ---- sổ việc trên đĩa ----
def _save_ledger() -> None:
    # Ghi hỏng thì thôi: sổ chỉ để nối lại sau khi máy chủ khởi động lại.
    with contextlib.suppress(Exception):
        _LEDGER.parent.mkdir(parents=True, exist_ok=True)
        staging = _LEDGER.with_suffix('.tmp')
        payload = json.dumps(list(_VIEC.values()), ensure_ascii=False, indent=1)
        staging.write_text(payload, encoding='utf-8')
        os.replace(staging, _LEDGER)


def _nap() -> None:
    try:
        records = json.loads(_LEDGER.read_text(encoding='utf-8'))
    except Exception:
        return
    if not isinstance(records, list):
        return
    for record in records:
        if isinstance(record, dict) and record.get('id'):
            _VIEC[str(record['id'])] = record


def _trim_oldest(book: dict) -> None:
    # Tag của việc Kanban, quy trình... không bao giờ qua bước nhận nuôi của khung chat, nên sổ
    # theo tag cần trần, không thì phình mãi theo thời gian máy chủ chạy.
    while len(book) > _TAG_LIMIT:
        book.pop(next(iter(book)))


def ghi_nhom(tag: str, pid: int) -> None:
    """Engine CLI vừa khởi động: ghi pid của nó (cũng là mã nhóm) theo tag của lượt."""
    if not POSIX or not tag or not pid:
        return
    with _LOCK:
        pids = _NHOM_THEO_TAG.setdefault(str(tag), [])
        if int(pid) not in pids:
            pids.append(int(pid))
        _trim_oldest(_NHOM_THEO_TAG)


# ---- engine không thoát khi hết lượt (Claude Code) ----
# Một lần render hay dựng video bật từ khung chat chạy xong mà không báo gì, cả trong chat lẫn
# chuông. Cách xét nhóm tiến trình ở trên không thấy việc của Claude Code: Naota giữ tiến trình
# `claude` sống giữa các lượt nên nó không thoát, SDK khởi động nó không kèm session riêng, và
# Bash tool của nó chạy mỗi lệnh trong một session MỚI. Thế là `nohup ffmpeg ... &` do Claude
# Code để lại không bao giờ được nhận nuôi, và `naota_job op=then` mất lời dặn khi hết lượt.
#
# Thay vào đó engine được khởi động với ENV_MARK=<dấu> trong môi trường. Mọi tiến trình nó bật
# đều thừa hưởng biến này (Claude Code chỉ lọc CLAUDE_CODE_* và BUN_* khỏi shell của nó), nên hết
# lượt, tiến trình nào mang dấu là việc của cuộc trò chuyện đó. Một nhóm được coi là bị bỏ lại khi
# một tiến trình gốc của nhóm mồ côi (cha nó không còn mang dấu vì shell bật nó đã thoát), hoặc
# khi tiến trình gốc là lệnh mà Bash tool của Claude Code vẫn đang chạy nền. Bản thân engine, các
# máy chủ MCP của nó và mọi thứ một engine còn sống đang giữ thì không tính.
ENV_MARK = 'NAOTA_BG_MARK'
_MARKS_BY_TAG: Dict[str, List[str]] = {}
_CLAUDE_SHELL = re.compile(r'shell-snapshots/snapshot-|pwd -P >\| \S*claude-[0-9a-f]+-cwd')
_EVAL_INNER = re.compile(r"\beval '(.*?)'(?: < /dev/null)?(?: && pwd -P|$)", re.S)
_SHELL_DASH_C = re.compile(r'^(/\S*/)?(sh|bash|zsh|dash)\s+(-\S+\s+)*-c\b')


def _engine_shell(cmd: str) -> bool:
    """Lệnh mà shell tool của engine còn đang chạy (tác vụ nền của Claude Code), không phải máy chủ của nó."""
    return _CLAUDE_SHELL.search(cmd) is not None or _SHELL_DASH_C.match(cmd) is not None


def _clean_mark(mark) -> str:
    return re.sub(r'[^\w:.-]', '_', str(mark or ''))[:120]


def env_mark(mark) -> dict:
    """Biến môi trường gắn cho tiến trình engine để sau này tìm lại được việc nó bật."""
    cleaned = _clean_mark(mark)
    if not POSIX or not cleaned:
        return {}
    return {ENV_MARK: cleaned}


def mark_for(tag) -> str:
    """Dấu của cuộc trò chuyện mà lượt `tag` thuộc về.

    Tag dashboard "chat:<sid>:<lượt>" cho ra "chat:<sid>", vì tiến trình engine giữ ấm giữa các
    lượt mang mãi dấu lúc nó khởi động. Tag khác (telegram:<id>, một việc) giữ nguyên.
    """
    text = str(tag or '')
    parts = text.split(':')
    if parts[0] != 'chat' or len(parts) < 3:
        return text
    return ':'.join(parts[:2])


def mark_env(env, tag):
    """Môi trường để khởi động engine cho lượt `tag`: `env` (None là môi trường của máy chủ) thêm
    dấu của cuộc trò chuyện, đồng thời ghi dấu cho lượt để nhận nuôi việc engine bỏ lại.

    Mọi engine CLI đều đi qua đây chứ không riêng Claude Code: shell tool nào bật lệnh trong
    session riêng cũng giấu chúng khỏi phép xét nhóm. Ngoài POSIX, `env` được trả lại nguyên vẹn.
    """
    mark = mark_for(tag)
    extra = env_mark(mark)
    if not extra:
        return env
    note_mark(tag, mark)
    base = os.environ if env is None else env
    return {**base, **extra}


def note_mark(tag: str, mark) -> None:
    """Lượt `tag` chạy trên một engine khởi động với env_mark(mark): nhận nuôi việc nó bỏ lại."""
    cleaned = _clean_mark(mark)
    if not POSIX or not tag or not cleaned:
        return
    with _LOCK:
        marks = _MARKS_BY_TAG.setdefault(str(tag), [])
        if cleaned not in marks:
            marks.append(cleaned)
        _trim_oldest(_MARKS_BY_TAG)


def _proc_entry(d: Path) -> Optional[dict]:
    try:
        stat = (d / 'stat').read_text()
        fields = _stat_fields(stat)
        command, workdir = _command_and_cwd(d, stat)
        return {
            'pid': int(d.name),
            'state': fields[0],
            'ppid': int(fields[1]),
            'pgid': int(fields[2]),
            'cmd': command,
            'cwd': workdir,
        }
    except Exception:
        return None


def _marked(mark: str) -> List[dict]:
    """Tiến trình còn sống có ENV_MARK=mark trong môi trường. Linux đọc /proc, macOS dùng `ps -E`."""
    needle = f'{ENV_MARK}={mark}'
    found: List[dict] = []
    if Path('/proc').is_dir():
        wanted = needle.encode('utf-8')
        for entry in _process_dirs():
            try:
                variables = (entry / 'environ').read_bytes().split(b'\0')
            except Exception:
                continue
            if wanted not in variables:
                continue
            parsed = _proc_entry(entry)
            if parsed:
                found.append(parsed)
        return found
    try:
        listing = subprocess.run(
            ['ps', '-A', '-E', '-ww', '-o', 'pid=,ppid=,pgid=,stat=,command='],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_NO_WINDOW,
        )
        for row in listing.stdout.splitlines():
            columns = row.split(None, 4)
            if len(columns) < 5 or needle not in columns[4].split():
                continue
            found.append(
                {
                    'pid': int(columns[0]),
                    'ppid': int(columns[1]),
                    'pgid': int(columns[2]),
                    'state': columns[3][:1],
                    'cmd': columns[4].split(f' {ENV_MARK}=')[0],
                    'cwd': '',
                }
            )
    except Exception:
        pass
    return found


def _watched_groups() -> set:
    with _LOCK:
        return {
            int(job.get('pgid') or 0)
            for job in _VIEC.values()
            if job.get('trang_thai') in ('run', 'bo_theo_doi')
        }


def groups_left_by_mark(mark) -> List[int]:
    """Các nhóm tiến trình mà engine mang dấu `mark` bỏ lại (xem ENV_MARK).

    Bỏ qua nhóm Naota đang theo dõi, nhóm của chính máy chủ và nhóm có tiến trình do máy chủ bật.
    """
    cleaned = _clean_mark(mark)
    if not POSIX or not cleaned:
        return []
    alive = [proc for proc in _marked(cleaned) if proc.get('state') != 'Z']
    if not alive:
        return []
    marked_pids = {proc['pid'] for proc in alive}
    try:
        server_group = os.getpgrp()
    except Exception:
        server_group = -1
    server_pid = os.getpid()
    watched = _watched_groups()
    by_group: Dict[int, List[dict]] = {}
    for proc in alive:
        by_group.setdefault(int(proc['pgid']), []).append(proc)
    left = []
    for pgid, members in by_group.items():
        if pgid <= 1 or pgid == server_group or pgid in watched:
            continue
        if any(proc['ppid'] == server_pid for proc in members):
            continue
        in_group = {proc['pid'] for proc in members}
        roots = [proc for proc in members if proc['ppid'] not in in_group]
        for root in roots:
            if root['ppid'] not in marked_pids or _engine_shell(str(root.get('cmd') or '')):
                left.append(pgid)
                break
    return sorted(left)


# ---- lời dặn "xong thì làm tiếp" ----
def dat_loi_dan(chat_id: str, text: str) -> None:
    """Model dặn: khi việc nền của lượt này xong thì làm tiếp `text` (tool naota_job op=then)."""
    chat = str(chat_id or '').strip()
    instruction = str(text or '').strip()
    if not chat or not instruction:
        return
    with _LOCK:
        _LOI_DAN[chat] = {'text': instruction[:2000], 'ts': time.time()}


def _lay_loi_dan(chat_id: str) -> str:
    with _LOCK:
        pending = _LOI_DAN.pop(str(chat_id or ''), None)
    if not pending:
        return ''
    if time.time() - float(pending.get('ts') or 0) > TUOI_LOI_DAN:
        return ''
    return str(pending.get('text') or '')


def _started_at(job: dict) -> float:
    return float(job.get('bat_dau') or 0)


def gan_loi_dan_cho_viec_dang_chay(chat_id: str, text: str) -> Optional[dict]:
    """Gắn lời dặn "xong thì..." vào việc ĐANG theo dõi (model nhớ ra ở lượt sau).

    Chọn việc mới nhất còn chạy của khung chat này. Không có thì trả None để người gọi giữ nó
    làm lời dặn chờ.
    """
    chat = str(chat_id or '')
    with _LOCK:
        running = [
            job
            for job in _VIEC.values()
            if job.get('chat_id') == chat and job.get('trang_thai') == 'run'
        ]
        if not running:
            return None
        newest = max(running, key=_started_at)
        newest['sau_khi_xong'] = str(text or '')[:2000]
        newest['noi_tiep'] = True
    _save_ledger()
    return dict(newest)


def drop_stopped_followups(chat_id: str, since: Optional[float] = None) -> int:
    """Chủ bấm Dừng trong khung chat này: phần "làm tiếp" mà lượt bị dừng đã hẹn sẽ không tự mở lượt.

    Chỉ bỏ hai thứ:
    - lời dặn chờ (naota_job op=then) của khung chat. Lượt bị dừng không tới bước nhận nuôi nên
      không bao giờ trao nó cho việc nào; để lại thì nó gắn nhầm vào việc của lượt sau trong
      tối đa TUOI_LOI_DAN giây;
    - phần làm tiếp của việc còn chạy bắt đầu trong lượt bị dừng (`bat_dau >= since`, `since` là
      lúc lượt đó bắt đầu; None là không có lượt nào chạy nên không việc nào bị đụng).

    Việc bắt đầu từ lượt trước giữ nguyên phần làm tiếp, và mọi việc vẫn chạy và vẫn báo khi xong:
    Dừng là dừng lượt, không dừng việc nền. Trả về số phần làm tiếp đã bỏ.
    """
    chat = str(chat_id or '').strip()
    if not chat:
        return 0
    dropped = 0
    changed = False
    with _LOCK:
        if _LOI_DAN.pop(chat, None) is not None:
            dropped += 1
        if since is not None:
            for job in _VIEC.values():
                if job.get('chat_id') != chat or job.get('trang_thai') != 'run':
                    continue
                if _started_at(job) < float(since):
                    continue
                if not (job.get('noi_tiep') or job.get('sau_khi_xong')):
                    continue
                job['noi_tiep'], job['sau_khi_xong'] = False, ''
                dropped += 1
                changed = True
    if changed:
        _save_ledger()
    return dropped


# ---- nhận theo dõi ----
def _new_job(pgid, label, workdir, brain_root, chat_id, followup, continues, depth) -> dict:
    return {
        'id': 'j' + uuid.uuid4().hex[:8],
        'pgid': int(pgid),
        'mo_ta': label,
        'cwd': workdir,
        'brain_root': str(brain_root or ''),
        'chat_id': str(chat_id or ''),
        'bat_dau': time.time(),
        'trang_thai': 'run',
        'sau_khi_xong': followup,
        'noi_tiep': continues,
        'do_sau': depth,
    }


def _register(jobs: List[dict]) -> None:
    with _LOCK:
        for job in jobs:
            _VIEC[job['id']] = job
    _save_ledger()
    _dam_bao_vong()


def _only_wrappers(members: List[dict]) -> bool:
    return all(_is_wrapper(str(member.get('cmd') or 'x').split()[0]) for member in members)


def nhan_nuoi_theo_tag(
    tag: str, brain_root: str, chat_id: str, *, hua: bool = False, do_sau: int = 0
) -> List[dict]:
    """Hết lượt: nhận theo dõi các nhóm tiến trình của engine còn sống.

    `hua` nghĩa là câu trả lời của lượt có hứa làm tiếp; khi đó việc nền xong sẽ mở lượt nối tiếp
    dù model không dặn gì. Trả về các việc vừa nhận (rỗng là không có gì chạy ngầm). Lời dặn chờ
    của khung chat luôn bị lấy khỏi hàng, vì không có việc thì nó vô nghĩa.
    """
    key = str(tag or '')
    with _LOCK:
        pids = list(_NHOM_THEO_TAG.pop(key, []))
        marks = _MARKS_BY_TAG.pop(key, [])
    followup = _lay_loi_dan(chat_id)
    adopted: List[dict] = []
    if not POSIX:
        return adopted
    for mark in marks:
        pids.extend(group for group in groups_left_by_mark(mark) if group not in pids)
    for pgid in pids:
        if not nhom_con_song(pgid):
            continue
        members = _thanh_vien(pgid)
        if is_engine_helper(members):
            continue
        if not mo_ta_lenh(members) or _only_wrappers(members):
            # Vừa fork, chưa kịp exec: đợi một chút rồi đọc lại.
            time.sleep(0.15)
            members = _thanh_vien(pgid) or members
            if is_engine_helper(members):  # thứ nó exec thành cũng có thể là tiến trình phụ
                continue
        workdir = next((member['cwd'] for member in members if member.get('cwd')), '')
        job = _new_job(
            pgid,
            mo_ta_lenh(members) or _DEFAULT_LABEL,
            workdir or str(brain_root or ''),
            brain_root,
            chat_id,
            followup,
            bool(followup) or bool(hua),
            int(do_sau or 0),
        )
        adopted.append(job)
    if adopted:
        _register(adopted)
    return [dict(job) for job in adopted]


def theo_doi_nhom(pgid: int, mo_ta: str, cwd: str, brain_root: str, chat_id: str) -> str:
    """Theo dõi NGAY một nhóm tiến trình chính Naota bật (terminal của engine API).

    Khác `nhan_nuoi_theo_tag` ở chỗ không cần chờ hết lượt để dò, vì Naota đã biết chắc mã nhóm.
    Trả về mã việc, hoặc chuỗi rỗng nếu không theo dõi được.
    """
    if not POSIX or not pgid or not chat_id:
        return ''
    followup = _lay_loi_dan(chat_id)
    job = _new_job(
        pgid,
        str(mo_ta or _DEFAULT_LABEL)[:200],
        str(cwd or ''),
        brain_root,
        chat_id,
        followup,
        bool(followup),
        0,
    )
    _register([job])
    return job['id']


def ngung_theo_doi(job_id: str) -> None:
    """Xoá một việc khỏi sổ mà không báo gì: model vừa tự tay dừng nó, báo lại là thừa."""
    with _LOCK:
        _VIEC.pop(str(job_id or ''), None)
    _save_ledger()


# Máy chủ MCP chạy stdio của chính engine có khi còn nán lại một chút sau khi engine thoát. Đó
# không phải việc của người dùng; nhận nuôi nó là báo nhầm "việc đã xong sau 3 giây: node
# mcp-server...". Nhóm chỉ gồm tiến trình kiểu này thì bỏ qua.
_ENGINE_HELPER = re.compile(r'(\bmcp\b|mcp-server|modelcontextprotocol|mcp_hub|codex mcp)', re.I)

# Tiến trình phụ mà một CÔNG CỤ giữ lại cho chính nó sau khi lệnh đã xong: HyperFrames giữ trình
# duyệt ấm 5 phút (`node .../hyperframes/dist/warmCheck.js 300000`), công cụ build giữ daemon cho
# lần build sau (service của esbuild, daemon Gradle và Kotlin, node dùng lại của MSBuild). Nhận
# nuôi chúng từng mở một lượt nối tiếp vô nghĩa ("[Background job finished] warmCheck.js
# 300000") hoặc giữ việc ở trạng thái chạy tới hết thời gian theo dõi. Chỉ xét tiến trình GỐC
# (xem is_engine_helper), nên bản thân `gradle build` vẫn được tính là việc.
_TOOL_HELPER = re.compile(
    r'(hyperframes[/\\]dist[/\\]warmCheck\.js'
    r'|\besbuild\b.*\s--service='
    r'|org\.gradle\.launcher\.daemon\.bootstrap\.GradleDaemon'
    r'|KotlinCompileDaemon'
    r'|MSBuild\.dll\b.*[/-]nodemode:)',
    re.I,
)


def is_tool_helper(command: str) -> bool:
    """Dòng lệnh là tiến trình phụ của một công cụ (_TOOL_HELPER), không bao giờ là việc của chủ."""
    return _TOOL_HELPER.search(str(command or '')) is not None


def _is_helper_command(command: str) -> bool:
    return _ENGINE_HELPER.search(command) is not None or is_tool_helper(command)


def is_engine_helper(members: List[dict]) -> bool:
    """Nhóm chỉ gồm tiến trình phụ: mọi tiến trình GỐC (cha không thuộc nhóm, tức thứ còn lại khi
    engine hay công cụ đã thoát) đều là máy chủ MCP hoặc tiến trình phụ của công cụ. Con của
    chúng tên gì cũng được."""
    alive = [member for member in members if member.get('state') != 'Z']
    if not alive:
        return False
    in_group = {member.get('pid') for member in alive}
    roots = [member for member in alive if member.get('ppid') not in in_group]
    if not roots:
        return False
    return all(_is_helper_command(str(root.get('cmd') or '')) for root in roots)


def co_nhom_song(tag: str) -> bool:
    """Tag còn nhóm tiến trình nào sống không, KHÔNG lấy khỏi sổ. Người gọi dùng để quyết có đợi
    một nhịp trước khi nhận nuôi hay không."""
    key = str(tag or '')
    with _LOCK:
        pids = list(_NHOM_THEO_TAG.get(key, []))
        marks = list(_MARKS_BY_TAG.get(key, []))
    if any(nhom_con_song(pid) for pid in pids):
        return True
    return any(groups_left_by_mark(mark) for mark in marks)


def bo_tag(tag: str) -> None:
    """Lượt không tới bước nhận nuôi (lỗi, bị dừng): quên tag để sổ không phình."""
    key = str(tag or '')
    with _LOCK:
        for book in (_NHOM_THEO_TAG, _MARKS_BY_TAG, _EXITING_BY_TAG):
            book.pop(key, None)


# ---- engine trả lời trước khi thoát (Antigravity) ----
# Naota đóng lượt Antigravity ngay khi agy in dòng kết quả, trong khi agy còn mất 2-3 giây tắt
# language server của nó. Nhận nuôi đúng lúc đó thì nhóm của chính agy trông như việc bị bỏ lại.
# Vì vậy lượt ghi lại event mà bộ đọc đặt khi agy đã thoát hẳn, và bước nhận nuôi chờ nó trước.
_EXITING_BY_TAG: Dict[str, List[threading.Event]] = {}


def note_engine_exiting(tag: str, gone: threading.Event) -> None:
    """Engine của lượt `tag` đã trả lời và đang thoát; `gone` được đặt khi nó thoát xong."""
    if not POSIX or not tag or gone is None:
        return
    with _LOCK:
        _EXITING_BY_TAG.setdefault(str(tag), []).append(gone)
        _trim_oldest(_EXITING_BY_TAG)


def wait_engine_exit(tag: str, timeout: float = 30.0) -> None:
    """Chờ mọi engine ghi cho `tag` thoát xong, tổng cộng không quá `timeout` giây."""
    with _LOCK:
        events = _EXITING_BY_TAG.pop(str(tag or ''), [])
    deadline = time.monotonic() + max(0.0, timeout)
    for gone in events:
        gone.wait(max(0.0, deadline - time.monotonic()))


# ---- tra cứu và dừng việc ----
def dang_chay(chat_id: str = '', brain_root: str = '') -> List[dict]:
    with _LOCK:
        jobs = [dict(job) for job in _VIEC.values() if job.get('trang_thai') == 'run']
    if chat_id:
        jobs = [job for job in jobs if job.get('chat_id') == chat_id]
    if brain_root:
        jobs = [job for job in jobs if job.get('brain_root') == brain_root]
    return sorted(jobs, key=_started_at)


def gan_day(chat_id: str = '', tran: int = 10) -> List[dict]:
    with _LOCK:
        jobs = [job for job in _VIEC.values() if not chat_id or job.get('chat_id') == chat_id]
        jobs = sorted(jobs, key=lambda job: -_started_at(job))[:tran]
        changed = _settle_unwatched(jobs)
        jobs = [dict(job) for job in jobs]
    if changed:
        _save_ledger()
    return jobs


def _member_ids(members: List[dict]) -> List[str]:
    """Dấu nhận diện một nhóm: "pid:thời điểm khởi động" của các thành viên còn sống (không có
    /proc thì phần thời điểm để trống)."""
    return sorted(
        {
            f'{member.get("pid")}:{member.get("start") or ""}'
            for member in members
            if member.get('state') != 'Z'
        }
    )


def _unwatched_state(v: dict) -> str:
    """Trạng thái của việc đã quá thời gian theo dõi.

    "ours" khi nhóm vẫn đúng là nhóm Naota từng theo dõi, "gone" khi không còn, "unknown" khi
    nhóm sống nhưng không có dấu nhận diện (ngừng theo dõi trước khi có dấu). Sau khi ngừng theo
    dõi, mã nhóm có thể chết rồi được một nhóm khác dùng lại (khởi động lại container là pid về
    đầu), nên mã nhóm còn sống chưa đủ: phải còn ít nhất một thành viên đã ghi dấu. Cập nhật dấu.
    """
    pgid = int(v.get('pgid') or 0)
    if not nhom_con_song(pgid):
        return 'gone'
    recorded = v.get('ids') or ()
    # Không có thời điểm khởi động (không /proc, như macOS) thì dấu chỉ là "pid:", và trưởng nhóm
    # của một nhóm dùng lại mã cũ cũng khớp được.
    if all(item.endswith(':') for item in recorded):
        return 'unknown'
    current = _member_ids(_thanh_vien(pgid))
    if not set(v['ids']) & set(current):
        return 'gone'
    v['ids'] = current
    return 'ours'


def _settle_unwatched(ds: List[dict]) -> bool:
    """Việc quá thời gian theo dõi mà nhóm đã mất thì đánh dấu "gone", để danh sách không báo còn chạy."""
    changed = False
    for job in ds:
        if job.get('trang_thai') != 'bo_theo_doi':
            continue
        if _unwatched_state(job) == 'gone':
            job['trang_thai'] = 'gone'
            changed = True
    return changed


def huy(job_id: str) -> Optional[dict]:
    """Dừng một việc bằng TERM cho cả nhóm; vòng theo dõi thấy nhóm chết sẽ báo như thường.

    Việc đã quá thời gian theo dõi (bo_theo_doi) vẫn dừng được khi nhóm của chính nó còn sống: nó
    được theo dõi lại từ lúc này để việc dừng cũng được báo như mọi việc khác.
    """
    with _LOCK:
        job = _VIEC.get(str(job_id or ''))
        if not job or job.get('trang_thai') not in ('run', 'bo_theo_doi'):
            return None
        if job['trang_thai'] == 'bo_theo_doi':
            state = _unwatched_state(job)
            if state == 'gone':
                job['trang_thai'] = 'gone'
                _save_ledger()
            if state != 'ours':
                return None
            job.update(trang_thai='run', watch_from=time.time())
            job.pop('ket_thuc', None)
        job['huy'] = True
    with contextlib.suppress(Exception):
        os.killpg(int(job['pgid']), signal.SIGTERM)
    _save_ledger()
    _dam_bao_vong()
    return dict(job)


def thoi_luong(giay: float) -> str:
    seconds = max(0, int(giay))
    if seconds < 60:
        return f'{seconds} giây'
    if seconds >= 3600:
        return f'{seconds // 3600} giờ {(seconds % 3600) // 60} phút'
    text = f'{seconds // 60} phút'
    if seconds % 60 and seconds < 600:
        text += f' {seconds % 60} giây'
    return text


# ---- vòng theo dõi ----
def dat_khi_xong(cb: Callable[[dict], Any]) -> None:
    global _on_finish
    _on_finish = cb


def _needs_better_label(label) -> bool:
    if label in ('', _DEFAULT_LABEL):
        return True
    return _is_wrapper(str(label or '').split(' ')[0])


def _drop(job: dict) -> None:
    with _LOCK:
        _VIEC.pop(job.get('id'), None)


def kiem_mot_luot(now: float = 0.0) -> List[dict]:
    """Một nhịp của vòng theo dõi, tách riêng để test gọi trực tiếp. Trả về các việc vừa KẾT THÚC."""
    moment = float(now) or time.time()
    finished: List[dict] = []
    with _LOCK:
        running = [job for job in _VIEC.values() if job.get('trang_thai') == 'run']
    dropped = False
    for job in running:
        if is_tool_helper(job.get('mo_ta')):
            # Tiến trình phụ của một công cụ (nhận nuôi trước khi nó exec, hoặc bởi bản cũ chưa có
            # phép xét này): bỏ theo dõi lặng lẽ, báo ra là mở một lượt nối tiếp vô nghĩa.
            _drop(job)
            dropped = True
            continue
        pgid = job.get('pgid') or 0
        if not nhom_con_song(pgid):
            job['trang_thai'] = 'huy' if job.get('huy') else 'xong'
            job['ket_thuc'] = moment
            workdir = job.get('cwd') or job.get('brain_root') or ''
            job['file_moi'] = file_moi(workdir, float(job.get('bat_dau') or moment))
            finished.append(job)
            continue
        # Lúc nhận nuôi, lệnh có khi mới fork (chỉ thấy vỏ "sh"); tới nhịp này nó đã exec thành
        # lệnh thật, nên cập nhật mô tả và thư mục cho báo cáo cuối dễ đọc.
        if _needs_better_label(job.get('mo_ta')):
            members = _thanh_vien(pgid)
            if is_engine_helper(members):
                _drop(job)
                dropped = True
                continue
            label = mo_ta_lenh(members)
            if label and label != job.get('mo_ta'):
                job['mo_ta'] = label
                workdir = next((member['cwd'] for member in members if member.get('cwd')), '')
                if workdir:
                    job['cwd'] = workdir
        watched_since = float(job.get('watch_from') or job.get('bat_dau') or moment)
        if moment - watched_since > TRAN_THEO_DOI:
            job['trang_thai'] = 'bo_theo_doi'
            job['ket_thuc'] = moment
            # Ghi dấu nhóm để sau này vẫn dừng được đúng nhóm này.
            job['ids'] = _member_ids(_thanh_vien(pgid))
            finished.append(job)
    if finished or dropped:
        _save_ledger()
    return [dict(job) for job in finished]


async def _goi_khi_xong(v: dict) -> None:
    callback = _on_finish
    if callback is None:
        return
    try:
        outcome = callback(v)
        if asyncio.iscoroutine(outcome):
            await outcome
    except Exception as exc:
        print(f'[tien trinh nen] báo xong lỗi: {type(exc).__name__}: {exc}')


async def _watch_loop() -> None:
    while True:
        try:
            for job in kiem_mot_luot():
                await _goi_khi_xong(job)
        except Exception as exc:
            print(f'[tien trinh nen] vòng theo dõi lỗi: {type(exc).__name__}: {exc}')
        if not dang_chay():
            return  # hết việc thì dừng; việc mới sẽ khởi động lại vòng
        await asyncio.sleep(NHIP_GIAY)


def _remember_loop() -> Optional[asyncio.AbstractEventLoop]:
    """Loop đang chạy của luồng này (None ở luồng phụ). Nhớ nó làm loop máy chủ khi chưa biết loop
    máy chủ nào còn sống."""
    global _server_loop
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if _server_loop is None or not _server_loop.is_running():
        _server_loop = current
    return current


def _dam_bao_vong() -> None:
    """Bảo đảm có đúng một vòng theo dõi chạy trên loop máy chủ, dù gọi từ luồng nào.

    `theo_doi_nhom` được gọi từ `coding_terminal.chay_nen`, mà hub chạy trong `asyncio.to_thread`.
    Luồng đó không có loop nên trước đây vòng không bao giờ khởi động và việc cứ "đang chạy" tới
    lần khởi động lại máy chủ. Giờ việc khởi động được chuyển sang loop máy chủ bằng
    `call_soon_threadsafe`, hàm này chạy lại ở đó và bật vòng.
    """
    global _watcher
    current = _remember_loop()
    target = _server_loop
    if target is None or target.is_closed() or not target.is_running():
        return  # chưa có loop máy chủ sống: khoi_dong() sẽ nhận việc ở lần bật sau
    if current is not target:
        try:
            target.call_soon_threadsafe(_dam_bao_vong)
        except RuntimeError:
            pass  # loop vừa đóng giữa chừng: như trường hợp trên
        return
    if _watcher is None or _watcher.done() or _watcher.get_loop() is not target:
        _watcher = target.create_task(_watch_loop())


def khoi_dong() -> None:
    """Máy chủ vừa bật: nạp sổ cũ và theo dõi tiếp các việc còn "run".

    Engine chạy trong session riêng nên việc nền sống qua lần khởi động lại máy chủ. Nhóm đã chết
    thì nhịp đầu của vòng theo dõi báo "xong", kèm file mới như thường.
    """
    _remember_loop()  # gọi trên loop máy chủ lúc khởi động, để luồng phụ chuyển vòng về đây
    _nap()
    if dang_chay():
        _dam_bao_vong()
