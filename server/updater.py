#!/usr/bin/env python
"""Stand-alone updater for a NAOSO installed from a git checkout.

The server launches it DETACHED, so it keeps going while the server it updates goes down:

    python updater.py --old-sha <sha> --old-version <v> --target <v> --port <p> --server-pid <pid>

Order of work: stop the server, fetch and merge the release (local edits are stashed first), pip
install, start, wait for /health. If /health never answers, the checkout is reset to <old-sha>,
pip runs again and the old server is started: an automatic rollback.

How the server is stopped and started depends on the platform (`service_mode`):
- windows: the stop/start .bat and .vbs scripts;
- systemd: systemctl (or a signal, when the unit runs as a normal user);
- launchd: a Mac with a KeepAlive job. The PID is NOT killed; `launchctl kickstart -k` swaps the
  process, see has_launchd_job;
- nohup: no service manager (a Mac without the job, a Linux without systemd). The PID is killed
  and uvicorn is started again in the background.

Standard library only, so the updater still runs when the new release broke a dependency.
"""

import argparse
import datetime
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'server'))
import release_repo  # noqa: E402  kho phát hành của NAOSO
import update_state as us  # noqa: E402
import winproc  # noqa: E402

# Started detached, the updater owns no console. On Windows a console-less process that runs a
# console program (git, pip, systemctl...) makes the system open a fresh window for that child, so
# the screen would flash black for the whole update. Every call below therefore passes this flag.
# The two exceptions on purpose are the starts of NAOSO itself: that process must outlive us.
_NO_WINDOW = winproc.no_window()

# The same official release branch that /version in main.py checks.
_RELEASE = (f'https://github.com/{release_repo.REPO}.git', release_repo.BRANCH)
_PORCELAIN = ['git', 'status', '--porcelain', '--untracked-files=no']
_PIP_ARGS = ('-m', 'pip', 'install', '-r', 'requirements.txt', '-q', '--prefer-binary')
_DEFAULT_PORT = '7777'


def _timestamp():
    return datetime.datetime.now().isoformat(timespec='seconds')


def _say(vi, en):
    """A sentence for the update screen, in the machine's interface language (`locale.ui_lang`).

    `localefmt` is imported late and any failure is swallowed: the code tree may be half way
    between two releases while we run, and a broken import must fall back to Vietnamese rather
    than break the update."""
    try:
        import localefmt

        return localefmt.chu(vi, en)
    except Exception:
        return vi


def _still_stashed(stash_oid):
    short = stash_oid[:12]
    return _say(
        f'Bản sao sửa đổi {short} vẫn trong git stash.',
        f'The copy of your changes {short} is still in git stash.',
    )


def _no_worker_text():
    return _say(
        'Không chạy được updater độc lập; NAOSO vẫn được giữ nguyên. ',
        'Could not start an independent updater; NAOSO has been left running. ',
    )


def _fail(result, error, phase='error'):
    """Write the final state of a failed run."""
    us.write_state({'phase': phase, 'result': result, 'error': error, 'finished_at': _timestamp()})


def log(msg):
    stamped = '[' + time.strftime('%H:%M:%S') + '] ' + str(msg)
    print(stamped, flush=True)
    try:
        with open(us.STATE_DIR / 'update.log', 'a', encoding='utf-8') as sink:
            sink.write(stamped + '\n')
    except Exception:
        pass


def run(cmd):
    log('$ ' + ' '.join(cmd))
    done = subprocess.run(
        cmd, cwd=str(ROOT), capture_output=True, text=True, creationflags=_NO_WINDOW
    )
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or '').strip()
        log(f'  (rc={done.returncode}) ' + detail[:500])
    return done


def venv_python():
    inside = 'Scripts/python.exe' if os.name == 'nt' else 'bin/python'
    candidate = ROOT / '.venv' / inside
    if candidate.exists():
        return str(candidate)
    return sys.executable


# ----- which service manager runs this install -----


def systemd_service_name(env_name=None, cgroup=None):
    """The unit of this install, also when it was installed under a custom name."""
    chosen = os.getenv('NAOTA_NAME', '') if env_name is None else env_name
    if chosen and re.fullmatch(r'[A-Za-z0-9._-]+', chosen):
        return chosen
    if cgroup is None:
        try:
            cgroup = Path('/proc/self/cgroup').read_text(encoding='utf-8')
        except OSError:
            cgroup = ''
    unit = re.search(r'(?:^|/)([A-Za-z0-9._-]+)\.service(?:/|$)', cgroup or '', re.MULTILINE)
    if unit:
        return unit.group(1)
    return 'naota'


def _probe(command, timeout=None):
    """Run a read-only helper (systemctl, launchctl, lsof, journalctl) without a window. None when
    the program cannot be run at all (missing, timed out...)."""
    try:
        return subprocess.run(
            command, capture_output=True, text=True, creationflags=_NO_WINDOW, timeout=timeout
        )
    except Exception:
        return None


def has_systemd():
    wanted = re.compile('^' + re.escape(systemd_service_name() + '.service') + r'\s', re.MULTILINE)
    listing = _probe(['systemctl', 'list-unit-files'])
    if listing is None:
        return False
    return listing.returncode == 0 and wanted.search(listing.stdout or '') is not None


LAUNCHD_LABEL = os.getenv('NAOTA_LAUNCHD_LABEL', 'com.naota.os')


def _launchd_job_target():
    return 'gui/' + str(os.getuid()) + '/' + LAUNCHD_LABEL


def launchd_plist_path(home=None):
    """The LaunchAgent plist of this install; None when missing or written for another checkout."""
    plist = Path(home or Path.home()) / 'Library' / 'LaunchAgents' / (LAUNCHD_LABEL + '.plist')
    try:
        body = plist.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    if str(ROOT / 'server') not in body:
        return None
    return plist


def has_launchd_job():
    """On a Mac where launchd runs NAOSO (a KeepAlive job) every restart MUST go through launchd.

    Lesson learned: the updater killed the server PID, KeepAlive respawned it at once while the
    updater also started its own uvicorn, and the two fought over port 7777 ("[Errno 48] address
    already in use" all over naota.log). The job label can be changed with NAOTA_LAUNCHD_LABEL
    (com.naota.os by default)."""
    if sys.platform != 'darwin':
        return False
    try:
        printed = _probe(['launchctl', 'print', _launchd_job_target()])
    except Exception:  # building the target needs os.getuid, absent on some platforms
        printed = None
    if printed is not None and printed.returncode == 0:
        return True
    # 2026-11-19: `launchctl print` fails when we run outside the login session (from a remote
    # shell, say). We then fell back to nohup and started a uvicorn unknown to launchd, which sat
    # on port 7777 for 8 days while the KeepAlive copy failed to bind every 10 s. Finding our own
    # plist on disk is proof enough that launchd owns this install.
    return launchd_plist_path() is not None


def service_mode(osname=None, systemd=None, launchd=None):
    """How the server is stopped and started here: windows, systemd, launchd or nohup. A Mac
    without a launchd job and a Linux without systemd both use nohup (kill the PID, start uvicorn)."""
    if (osname or os.name) == 'nt':
        return 'windows'
    if launchd is None:
        launchd = has_launchd_job()
    if launchd:
        return 'launchd'
    if systemd is None:
        systemd = has_systemd()
    return 'systemd' if systemd else 'nohup'


# ----- processes -----


def _poll(check, timeout_s, pause):
    """Call `check` every `pause` seconds until it is true (True) or `timeout_s` passed (False)."""
    give_up_at = time.time() + timeout_s
    while time.time() < give_up_at:
        if check():
            return True
        time.sleep(pause)
    return False


def _process_exists(pid):
    try:
        os.kill(pid, 0)  # signal 0 only asks whether the process exists
    except OSError:
        return False
    return True


def _send(pid, signum):
    """Deliver a signal; False when the process is already gone (or not ours)."""
    try:
        os.kill(pid, signum)
    except OSError:
        return False
    return True


def _kill_pid(pid, timeout_s=15):
    """SIGTERM, then SIGKILL if the process is still there after `timeout_s` seconds."""
    if not _send(pid, signal.SIGTERM):
        return
    if _poll(lambda: not _process_exists(pid), timeout_s, 0.5):
        return
    _send(pid, signal.SIGKILL)


def _pids_on_port(port):
    """PIDs LISTENING on the port (lsof exists on Macs and most Linux systems); used when no
    --server-pid was given. A bare `lsof -ti tcp:<port>` would also list every client connected to
    the port (cloudflared, the browser), and killing those does not stop the server."""
    listing = _probe(['lsof', '-t', f'-iTCP:{port}', '-sTCP:LISTEN'])
    if listing is None:
        return []
    words = (listing.stdout or '').split()
    try:
        return [int(word) for word in words if word.strip().isdigit()]
    except ValueError:  # a digit int() refuses, such as a superscript
        return []


def _other_pids_on_port(port):
    me = os.getpid()
    return [pid for pid in _pids_on_port(port) if pid != me]


def _unit_value(service_name, prop):
    """One property of the systemd unit, '' when unknown (`systemctl show` needs no privileges)."""
    shown = _probe(['systemctl', 'show', '-p', prop, '--value', f'{service_name}.service'], 15)
    if shown is None or shown.returncode != 0:
        return ''
    return (shown.stdout or '').strip()


def _unit_main_pid(service_name):
    value = _unit_value(service_name, 'MainPID')
    if not value.isdigit():
        return 0
    return int(value)


def _systemctl(action):
    subprocess.run(
        ['systemctl', action, systemd_service_name()],
        capture_output=True,
        text=True,
        creationflags=_NO_WINDOW,
    )


# ----- stop and start -----


def stop_server(mode, server_pid=0, port=''):
    if mode == 'windows':
        run(['cmd', '/c', str(ROOT / 'stop-naota.bat')])
        return
    if mode == 'systemd':
        _systemctl('stop')
        return
    if mode == 'systemd-signal':
        # A normal user may not stop a system unit. The old server keeps serving while the release
        # is merged and installed; start_server replaces it by signal and systemd's Restart= then
        # brings the new code up.
        log('Không có quyền dừng service hệ thống: server cũ chạy tiếp tới bước khởi động lại.')
        return
    if mode == 'launchd':
        # Deliberately stop nothing: a kill now makes KeepAlive respawn at once, and that copy would
        # fight over the port with the one we start later. The old server keeps serving during
        # pull and pip (git does not touch a running process); the only swap is kickstart -k.
        log(
            f'launchd đang giữ job {_launchd_job_target()} → bỏ qua bước dừng, '
            + 'đổi ca bằng launchctl kickstart -k ở bước khởi động.'
        )
        return
    # nohup: kill exactly the server's PID. We run in our own session, so we survive it.
    victims = [server_pid] if server_pid else []
    me = os.getpid()
    victims += [pid for pid in _pids_on_port(port) if pid not in victims and pid != me]
    if not victims:
        log('Không tìm thấy tiến trình server để dừng (có thể đã tắt).')
    for pid in victims:
        log(f'Dừng PID {pid}…')
        _kill_pid(pid)


def start_server(mode, port=''):
    if mode == 'windows':
        subprocess.Popen(
            ['wscript.exe', '//nologo', str(ROOT / 'start-naota.vbs')],
            cwd=str(ROOT),
            creationflags=0x00000008,  # DETACHED_PROCESS: the new server must outlive the updater
        )
    elif mode == 'systemd':
        _systemctl('start')
    elif mode == 'systemd-signal':
        _restart_unit_by_signal(port)
    elif mode == 'launchd':
        _restart_under_launchd(port)
    else:  # nohup: start uvicorn in the background like install.sh (no systemd)
        _start_nohup(port)


def _restart_unit_by_signal(port):
    """Signal the unit's process; we run as the same user, so no privileges are needed. We wait for
    the old process to exit (or poll_health would get its answer), then systemd's Restart= and
    RestartSec= bring the unit back on the new code."""
    unit = systemd_service_name()
    main_pid = _unit_main_pid(unit)
    targets = [main_pid] if main_pid else _other_pids_on_port(port)
    if not targets:
        log(f'{unit}.service không có tiến trình đang chạy, chờ systemd tự bật lại.')
    for pid in targets:
        log(f'Khởi động lại {unit}.service bằng tín hiệu (PID {pid})…')
        _kill_pid(pid, 30)


# Seconds we give launchd KeepAlive to start a server before we start one ourselves.
LAUNCHD_RESPAWN_WAIT_S = 45


def _kickstart():
    return run(['launchctl', 'kickstart', '-k', _launchd_job_target()]).returncode == 0


def _restart_under_launchd(port):
    # kickstart -k: launchd stops the running copy and starts the new one itself. One single
    # conductor, so two processes can never bind the port together.
    if _kickstart():
        return
    # The job is not loaded in this session (or launchctl cannot reach it): load our plist and retry.
    plist = launchd_plist_path()
    if plist is not None:
        run(['launchctl', 'bootstrap', f'gui/{os.getuid()}', str(plist)])
        if _kickstart():
            return
    # Still nothing. Stop the running copy and let KeepAlive start the new code. We do not start our
    # own uvicorn while launchd might: such an outside copy is exactly what held the port on
    # 2026-11-19.
    listen_port = port or _DEFAULT_PORT
    running = _other_pids_on_port(listen_port)
    if running:
        log(
            _say(
                'launchctl không đổi ca được: dừng bản đang chạy để launchd KeepAlive tự bật lại.',
                'launchctl could not swap the server: '
                'stopping the running copy so launchd KeepAlive restarts it.',
            )
        )
    else:
        log(
            _say(
                'launchctl không đổi ca được và không có bản nào đang chạy.',
                'launchctl could not swap the server and no copy is running.',
            )
        )
    for pid in running:
        _kill_pid(pid)
    # Last resort: when launchd brings nothing up (a plist left from an old install, an agent that
    # was switched off) NAOSO must not stay dead until someone starts it by hand. An outside copy
    # beats none, and port_guard returns the port to launchd once launchd's own copy starts.
    if _listener_appears(listen_port, LAUNCHD_RESPAWN_WAIT_S):
        return
    log(
        _say(
            'launchd không bật lại NAOSO: khởi động trực tiếp để NAOSO không nằm chết.',
            'launchd did not bring NAOSO back: starting it directly so it does not stay down.',
        )
    )
    _start_nohup(port)


def _listener_appears(port, timeout_s):
    """True as soon as some other process listens on `port`; False after `timeout_s` seconds."""
    stop_at = time.monotonic() + max(0.0, float(timeout_s))
    while not _other_pids_on_port(port):
        if time.monotonic() >= stop_at:
            return False
        time.sleep(1)
    return True


def _start_nohup(port=''):
    """Run uvicorn in the background the way install.sh does (when no service manager exists)."""
    bind_host = os.getenv('NAOTA_HOST', '127.0.0.1')
    output = open(us.STATE_DIR / 'naota.log', 'a', encoding='utf-8')
    child_env = dict(os.environ)
    child_env['NAOTA_STATE_DIR'] = os.getenv('NAOTA_STATE_DIR', str(us.STATE_DIR))
    command = [venv_python(), '-m', 'uvicorn', 'main:app', '--host', bind_host]
    command += ['--port', str(port or _DEFAULT_PORT)]
    # No console flag on purpose: this server must live on after the updater exits.
    subprocess.Popen(
        command,
        cwd=str(ROOT / 'server'),
        stdout=output,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=child_env,
    )


# ----- local edits and the git tree -----


def git_dirty():
    return bool((run(_PORCELAIN).stdout or '').strip())


def _newest_stash():
    top = run(['git', 'rev-parse', '--verify', '-q', 'refs/stash'])
    if top.returncode != 0:
        return ''
    return (top.stdout or '').strip()


def stash_local_changes():
    """(stash commit, error). On failure a recoverable backup is left in place."""
    status = run(_PORCELAIN)
    if status.returncode != 0:
        return '', _say(
            'Không kiểm tra được các sửa đổi cục bộ; dừng cập nhật để tránh mất dữ liệu.',
            'Could not check local changes; update stopped to avoid losing data.',
        )
    if not (status.stdout or '').strip():
        return '', ''
    before = _newest_stash()
    pushed = run(['git', 'stash', 'push', '-m', 'naota-auto-update'])
    after = _newest_stash()
    if pushed.returncode == 0 and after and after != before:
        return after, ''
    return '', _say(
        'Không cất được sửa đổi cục bộ; dừng cập nhật. '
        'Kiểm tra git stash list và update.log trước khi thử lại.',
        'Could not stash local changes; update stopped. '
        'Check git stash list and update.log before trying again.',
    )


def restore_local_changes(stash_oid):
    """Re-apply exactly our backup. On a conflict the index is cleaned but the backup is kept."""
    applied = run(['git', 'stash', 'apply', '--index', stash_oid])
    if applied.returncode == 0:
        return True, ''
    reset = run(['git', 'reset', '--hard', 'HEAD'])
    fallback = _say('Xung đột khi khôi phục.', 'Conflict while restoring.')
    detail = (applied.stderr or applied.stdout or fallback).strip()[:500]
    if reset.returncode != 0:
        detail += _say(
            ' Không dọn được xung đột; cần kiểm tra cây git bằng tay.',
            ' Could not clean up the conflict; check the git tree by hand.',
        )
    return False, detail


# Runtime state the server writes into STATE_DIR (server/ by default) but that older releases tracked in git.
# Releases kept committing new copies, so the stash of a running install conflicted with the release on every update.
# Only these exact paths are handled; a conflict on any other file keeps the stash behaviour above.
RUNTIME_STATE_FILES = (
    "server/engine_down_notified.json",
    "server/mcp-stdio-pids.json",
    "server/push_policy.json",
)




def _write_runtime_file(rel, data):
    path = ROOT / rel
    try:
        path.parent.mkdir(parents=True, exist_ok=True)   # git drops a folder the merge left empty
        path.write_bytes(data)
        return True
    except OSError as e:
        log(f"Could not write {rel} back: {e}")
        return False




def drop_update_stash(stash_oid, restored):
    """Delete the backup only when it was applied and is still the newest stash entry."""
    if restored and _newest_stash() == stash_oid:
        return run(['git', 'stash', 'drop', 'stash@{0}']).returncode == 0
    return False


# Files the server writes at run time into STATE_DIR (server/ by default) that older releases kept
# under git. Releases kept committing fresh copies, so a running install's stash clashed with the
# release on every update. Only these exact paths get this treatment; any other conflicting file
# goes through the normal stash path.
RUNTIME_STATE_FILES = (
    'server/engine_down_notified.json',
    'server/mcp-stdio-pids.json',
    'server/push_policy.json',
)


def set_aside_runtime_state():
    """Keep this machine's copy of each tracked runtime file out of both the stash and the merge.

    Returns {path: bytes} for every listed file that HEAD tracks and that was changed here, after
    restoring HEAD's copy on disk. put_back_runtime_state writes the bytes back afterwards."""
    kept = {}
    for rel in RUNTIME_STATE_FILES:
        local = ROOT / rel
        if local.is_symlink() or not local.is_file():
            continue
        if run(['git', 'cat-file', '-e', f'HEAD:{rel}']).returncode != 0:
            continue  # untracked: stash and merge already leave it alone
        if run(['git', 'diff', '--quiet', 'HEAD', '--', rel]).returncode != 1:
            continue  # equal to HEAD, or git could not say: nothing local to keep
        try:
            content = local.read_bytes()
        except OSError:
            continue
        if run(['git', 'checkout', 'HEAD', '--', rel]).returncode == 0:
            kept[rel] = content
            continue
        log(f'Could not set {rel} aside; it goes into the stash as before.')
        _restore_file_bytes(rel, content)
    return kept


def _restore_file_bytes(rel, data):
    target = ROOT / rel
    try:
        target.parent.mkdir(parents=True, exist_ok=True)  # git removes a folder the merge emptied
        target.write_bytes(data)
    except OSError as exc:
        log(f'Could not write {rel} back: {exc}')
        return False
    return True


def put_back_runtime_state(saved):
    """Restore the bytes set_aside_runtime_state kept, tracked or not by now."""
    for rel, content in (saved or {}).items():
        unmerged = run(['git', 'ls-files', '-u', '--', rel]).stdout or ''
        if unmerged.strip():
            log(f'{rel} is in a git conflict; not overwritten.')
        else:
            _restore_file_bytes(rel, content)


# ----- fetching and merging the release -----


def release_source():
    """The same official release branch that /version checks in main.py."""
    return _RELEASE


def _tree_is_clean():
    status = run(_PORCELAIN)
    return status.returncode == 0 and not (status.stdout or '').strip()


def _head_hien_tai() -> str:
    return (run(['git', 'rev-parse', 'HEAD']).stdout or '').strip()


def _refused(args, error, tree_safe):
    """A failed git step that never ran, in the shape callers expect."""
    return subprocess.CompletedProcess(args, 1, '', error), tree_safe


def merge_release():
    """Fetch and merge the release, keeping local commits.

    Returns (git result, whether the work tree is safe). A failed merge is aborted before the caller
    puts its stash back; if the abort itself fails, the backup is left untouched for a manual fix."""
    remote, branch = release_source()
    start_head = _head_hien_tai()
    if not start_head or remote.startswith('-') or branch.startswith('-'):
        problem = _say(
            'Không xác định được HEAD hoặc nguồn phát hành hợp lệ.',
            'Could not determine HEAD or a valid release source.',
        )
        return _refused(['git', 'fetch'], problem, True)
    if run(['git', 'symbolic-ref', '-q', '--short', 'HEAD']).returncode != 0:
        problem = _say(
            'detached HEAD: hãy chọn một nhánh trước khi cập nhật.',
            'detached HEAD: check out a branch before updating.',
        )
        return _refused(['git', 'merge'], problem, True)
    if not _tree_is_clean():
        problem = _say(
            'Cây git chưa sạch sau khi cất sửa đổi; dừng cập nhật để giữ dữ liệu.',
            'The git tree is not clean after stashing changes; update stopped to keep your data.',
        )
        return _refused(['git', 'merge'], problem, False)
    fetched = run(['git', 'fetch', remote, branch])
    if fetched.returncode != 0:
        return fetched, True
    merged = run(['git', 'merge', '--no-edit', 'FETCH_HEAD'])
    if merged.returncode == 0:
        if _tree_is_clean():
            return merged, True
        problem = _say(
            'Đã hợp nhất nhưng cây git còn sửa đổi ngoài dự kiến; dừng cập nhật.',
            'Merged, but the git tree has unexpected changes; update stopped.',
        )
        return subprocess.CompletedProcess(merged.args, 1, merged.stdout, problem), False
    if run(['git', 'rev-parse', '--verify', '-q', 'MERGE_HEAD']).returncode == 0:
        abort = run(['git', 'merge', '--abort'])
        safe = abort.returncode == 0 and _head_hien_tai() == start_head and _tree_is_clean()
        return merged, safe
    return merged, _head_hien_tai() == start_head and _tree_is_clean()


def chan_doan_pull(pull_out: str) -> str:
    """Explain why a healthy server did not reach a higher VERSION after the release merge."""
    lowered = (pull_out or '').strip().lower()
    remote, branch = release_source()
    source = f'{remote}/{branch}'
    if 'up to date' in lowered or 'up-to-date' in lowered:
        return _say(
            f'Nguồn phát hành {source} chưa có phiên bản mới hơn. '
            'Nếu chạy bằng Docker hoặc bản đóng gói, hãy cập nhật image thay vì nút này.',
            f'The release source {source} has no newer version yet. '
            'If you run Docker or a packaged build, update the image instead of using this button.',
        )
    return _say(
        f'Đã hợp nhất {source} nhưng VERSION không tăng như dự kiến. '
        'Kiểm tra phiên bản trên nhánh phát hành và update.log.',
        f'Merged {source} but VERSION did not go up as expected. '
        'Check the version on the release branch and update.log.',
    )


# Known fetch/merge failures after the conflict case: (fragments of git's output, vi, en).
_GIT_FAILURES = (
    (
        ('not possible to fast-forward', 'diverging', 'diverged'),
        'Lịch sử nhánh phát hành và nhánh hiện tại khác nhau, Git chưa hợp nhất được. '
        'Các commit riêng vẫn ở nhánh hiện tại; xem update.log để xử lý bằng tay.',
        'The release branch history and the current branch have diverged, so Git could not merge. '
        'Your commits are still on the current branch; see update.log to fix it by hand.',
    ),
    (
        ('you are not currently on a branch',),
        'Máy đang ở trạng thái detached HEAD; hãy chọn một nhánh trước khi cập nhật.',
        'This machine is on a detached HEAD; check out a branch before updating.',
    ),
    (
        ('authentication', 'permission denied', '403'),
        'GitHub từ chối quyền truy cập. Kiểm tra lại thông tin đăng nhập git của máy.',
        "GitHub denied access. Check this machine's git credentials.",
    ),
    (
        ('could not resolve host', 'unable to access', 'connection', 'timed out'),
        'Không nối được tới GitHub. Kiểm tra mạng rồi bấm cập nhật lại.',
        'Could not reach GitHub. Check the network, then press update again.',
    ),
    (
        ('local changes', 'would be overwritten'),
        'Có file cục bộ chặn bản phát hành. Kiểm tra git status, '
        'cất hoặc đổi tên file đó rồi cập nhật lại; bản sao sửa đổi đã cất vẫn ở git stash.',
        'A local file is blocking the release. Check git status, stash or rename that file, '
        'then update again; the stashed copy of your changes is still in git stash.',
    ),
)


def _conflict_text(output, merge_aborted):
    remote, branch = release_source()
    files = list(dict.fromkeys(re.findall(r'Merge conflict in (\S+)', output, re.IGNORECASE)))
    listed = ''
    if files:
        listed = ': ' + ', '.join(files[:5])
        extra = len(files) - 5
        if extra > 0:
            listed += _say(f' và {extra} file khác', f' and {extra} other files')
    lead_vi = 'Bản phát hành xung đột với code sửa riêng' + listed
    lead_en = 'The release conflicts with your own code changes' + listed
    if not merge_aborted:
        return _say(
            lead_vi + '. Chưa hủy được lần hợp nhất; '
            'kiểm tra git status và giữ nguyên git stash trước khi sửa bằng tay.',
            lead_en + '. The merge could not be aborted; '
            'check git status and keep the git stash before fixing it by hand.',
        )
    manual = f'git fetch {remote} {branch} && git merge FETCH_HEAD'
    return _say(
        lead_vi + '. Updater đã hủy lần hợp nhất; commit riêng giữ nguyên. '
        f'Cần gộp tay: {manual}, sửa xung đột rồi commit.',
        lead_en + '. The updater aborted the merge; your commits are kept. '
        f'Merge by hand: {manual}, fix the conflicts, then commit.',
    )


def chan_doan_pull_hong(
    loi: str, nhanh: str = '', theo_doi: str = '', merge_aborted: bool = True
) -> str:
    """Turn a fetch/merge failure into advice, never telling people to throw commits away."""
    output = (loi or '').strip()
    lowered = output.lower()
    if 'conflict' in lowered or 'automatic merge failed' in lowered:
        return _conflict_text(output, merge_aborted)
    for fragments, vi, en in _GIT_FAILURES:
        detached = fragments[0] == 'you are not currently on a branch' and nhanh == 'HEAD'
        if detached or any(fragment in lowered for fragment in fragments):
            return _say(vi, en)
    return ''


# ----- install, health, version -----


def pip_install():
    """Install the libraries and HAND THE RESULT BACK so the caller checks it (nobody used to).

    A failing pip (network lost midway, a package pulled from PyPI, two NAOSO releases wanting
    clashing versions) is one of the two roads to "updated, now nothing runs": the new server lacks
    a library and does not start, then the rollback runs pip too and fails the same way. Ignoring
    the code kept both failures silent and the user only saw a vague sentence."""
    # --prefer-binary: when a package stops shipping a wheel for this machine (cryptography has none
    # for 32-bit Windows since 49 nor ARM64 Windows since 47) pip picks its newest release that still
    # has one, instead of a source build a PC without compilers cannot finish.
    result = run([venv_python(), *_PIP_ARGS])
    if result.returncode != 0:
        log(f'pip LỖI (rc={result.returncode}). Server sắp tới nhiều khả năng KHÔNG lên được.')
    return result


def read_current_version():
    try:
        return (ROOT / 'VERSION').read_text(encoding='utf-8').strip()
    except Exception:
        return '0.0.0'


def poll_health(port, timeout_s=90):
    health_url = f'http://127.0.0.1:{port}/health'

    def answered():
        try:
            with urllib.request.urlopen(health_url, timeout=4) as answer:
                return answer.status == 200
        except Exception:
            return False

    return _poll(answered, timeout_s, 3)


# ----- why the new version did not start -----
# A release once crashed on start under Python 3.15 (a TypeError in accept_guard). The updater rolled
# back, the old server's start rotated or appended to the same log, and the screen only said "the
# new version failed": nobody knew why until it was run by hand. So the failed start's own output is
# now read BEFORE the rollback; its last lines go to update.log and its error line to the screen.
LOG_TAIL_LINES = 40
_LOG_READ_MAX = 256 * 1024
_ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
_ERROR_PREFIX = re.compile(r'^(ERROR|CRITICAL):\s*')
_EXCEPTION_LINE = re.compile(r'[A-Za-z_][\w.]*(:|$)')
_ERROR_WORD = re.compile(r'\b(ERROR|CRITICAL|Error|Exception)\b')


def _server_log_files():
    """Where the server writes: server/naota.log for start-naota.vbs, install.sh and
    naota-autostart.sh; the state folder's naota.log for a nohup start from here (often the same
    file, so it is listed once)."""
    unique = {}
    for candidate in (ROOT / 'server' / 'naota.log', us.STATE_DIR / 'naota.log'):
        try:
            identity = os.path.normcase(str(candidate.resolve()))
        except OSError:
            identity = str(candidate)
        unique.setdefault(identity, candidate)
    return list(unique.values())


def mark_server_logs():
    """Note where each server log ends now, so the next start's lines can be told from older ones."""
    ends = {}
    for path in _server_log_files():
        try:
            info = path.stat()
        except OSError:
            ends[str(path)] = (0, None)
        else:
            ends[str(path)] = (info.st_size, info.st_ino)
    return {'files': ends, 'since': time.time()}


def _log_text_since(mark):
    """What the server logs gained since `mark`. A file that was rotated or rewritten
    (start-naota.vbs moves naota.log away and opens a new one) is read from its start."""
    chunks = []
    for path, (old_size, old_inode) in mark.get('files', {}).items():
        try:
            info = os.stat(path)
            same_file = info.st_ino == old_inode and info.st_size >= old_size
            offset = max(old_size if same_file else 0, info.st_size - _LOG_READ_MAX)
            with open(path, 'rb') as handle:
                handle.seek(offset)
                fresh = handle.read().decode('utf-8', 'replace')
        except OSError:
            continue
        if fresh.strip():
            chunks.append(fresh)
    return '\n'.join(chunks)


def _read_journal(since):
    """A systemd service logs to the journal rather than to a file."""
    unit = systemd_service_name()
    try:
        since_arg = f'@{int(since)}'
    except Exception:  # noqa: BLE001 - an unusable mark: nothing to ask the journal for
        return ''
    for scope in ([], ['--user']):
        command = ['journalctl', *scope, '-u', unit, '--since', since_arg]
        command += ['--no-pager', '-o', 'cat', '-n', '400']
        read = _probe(command, 20)  # None: no journalctl, so no journal to report
        if read is not None and read.returncode == 0 and (read.stdout or '').strip():
            return read.stdout
    return ''


def startup_error(text):
    """The single line saying why a start failed: the exception line of the last traceback, else
    the last line reporting an error (uvicorn's "ERROR: [Errno 98] ..."). '' when there is none."""
    lines = [_ANSI.sub('', raw).rstrip() for raw in (text or '').splitlines()]
    traceback_at = -1
    for index, line in enumerate(lines):
        if 'Traceback (most recent call last)' in line:
            traceback_at = index
    if traceback_at >= 0:
        for line in lines[traceback_at + 1 :]:
            body = _ERROR_PREFIX.sub('', line)
            if not body or body[0].isspace() or body.startswith('Traceback'):
                continue
            if _EXCEPTION_LINE.match(body):
                return body.strip()[:300]
    for line in reversed(lines):
        if line.strip() and _ERROR_WORD.search(line):
            return line.strip()[:300]
    return ''


def record_startup_failure(mode, mark):
    """Copy the failed start's output into update.log; return its error line ('' if none found)."""
    text = _log_text_since(mark)
    if mode in ('systemd', 'systemd-signal'):
        journal = _read_journal(mark.get('since', time.time()))
        text = '\n'.join(part for part in (text, journal) if part.strip())
    tail = [line.rstrip() for line in text.splitlines() if line.strip()][-LOG_TAIL_LINES:]
    if not tail:
        log(
            _say(
                'Bản mới không ghi gì ra log lúc khởi động.',
                'The new version wrote nothing to its log while starting.',
            )
        )
        return ''
    count = len(tail)
    log(
        _say(
            f'Log của bản mới lúc khởi động ({count} dòng cuối):',
            f"The new version's log while starting (last {count} lines):",
        )
    )
    for line in tail:
        log('  | ' + _ANSI.sub('', line)[:500])
    cause = startup_error(text)
    if cause:
        log(_say('Lỗi khởi động: ', 'Startup error: ') + cause)
    return cause


# ----- leaving NAOSO's cgroup under systemd -----


def _systemd_worker_command(a, service_name, user=False):
    """The systemd-run command that relaunches us as a separate unit. `user=True` asks the user's
    own systemd manager, for a service running as a normal user, who may not create system units
    ("Interactive authentication required"); that unit is outside the service's cgroup too."""
    command = ['systemd-run']
    if user:
        command.append('--user')
    command += [
        '--quiet',
        '--collect',
        f'--unit=naota-update-{os.getpid()}',
        '--property=Type=exec',
    ]
    if not user:
        command += [f'--property=User={os.getuid()}', f'--property=Group={os.getgid()}']
    command.append(f'--working-directory={ROOT}')
    environment = (
        ('NAOTA_NAME', service_name),
        ('NAOTA_PORT', a.port),
        ('NAOTA_STATE_DIR', us.STATE_DIR),
        ('NAOTA_HOST', os.getenv('NAOTA_HOST', '127.0.0.1')),
        ('HOME', os.getenv('HOME', str(Path.home()))),
        ('PATH', os.getenv('PATH', '')),
    )
    command += [f'--setenv={name}={value}' for name, value in environment]
    command += [sys.executable, str(Path(__file__).resolve())]
    command += ['--old-sha', a.old_sha, '--old-version', a.old_version, '--target', a.target]
    command += ['--port', str(a.port), '--server-pid', str(a.server_pid), '--systemd-worker']
    if user:
        command.append('--restart-by-signal')
    return command


def _session_bus_environment():
    """Environment for `systemd-run --user` started from a system service (no session variables)."""
    env = dict(os.environ)
    runtime_dir = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    # Without linger /run/user may be readable by root only, so even a stat is refused. That once
    # crashed the updater and left the screen on "preparing" for good; an unreadable runtime folder
    # only means there is no user bus.
    try:
        if Path(runtime_dir).is_dir():
            env['XDG_RUNTIME_DIR'] = runtime_dir
            if not env.get('DBUS_SESSION_BUS_ADDRESS') and Path(runtime_dir, 'bus').exists():
                env['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={runtime_dir}/bus'
    except OSError:
        pass
    return env


def _try_systemd_run(command, env=None):
    """One systemd-run try: (succeeded, error text)."""
    try:
        launched = subprocess.run(
            command,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            creationflags=_NO_WINDOW,
            timeout=30,
            env=env,
        )
    except Exception as exc:
        return False, f'{type(exc).__name__}: {exc}'
    return launched.returncode == 0, (launched.stderr or launched.stdout or '').strip()


def _manual_update_hint(service_name):
    account = os.getenv('USER') or os.getenv('LOGNAME') or str(os.getuid())
    steps = (
        f'cd {ROOT} && git pull --ff-only && .venv/bin/python -m pip install -r requirements.txt '
        f'&& sudo systemctl restart {service_name}'
    )
    linger = f'sudo loginctl enable-linger {account}'
    return _say(
        f' Cập nhật tay: {steps}. Để nút Cập nhật chạy được: {linger}.',
        f' Update by hand: {steps}. To make the Update button work: {linger}.',
    )


def _launch_systemd_worker(a):
    """Move the updater out of NAOSO's cgroup before the systemd service is stopped."""
    service_name = systemd_service_name()
    system_command = _systemd_worker_command(a, service_name)
    log(f'Tách updater khỏi {service_name}.service bằng systemd-run…')
    ok, error = _try_systemd_run(system_command)
    if ok:
        return True
    log(f'  systemd-run: {error[:400]}')
    # A service with User= set may neither create system units nor stop itself. The user's own
    # manager can host the worker, which then restarts NAOSO by signal. Only Restart=always brings a
    # unit back after SIGTERM: on-failure and the like treat SIGTERM as a clean exit.
    hint = ''
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        if _unit_value(service_name, 'Restart') == 'always':
            log('Thử systemd-run --user (service chạy dưới user thường)…')
            user_command = _systemd_worker_command(a, service_name, user=True)
            user_ok, user_error = _try_systemd_run(user_command, _session_bus_environment())
            if user_ok:
                return True
            log(f'  systemd-run --user: {user_error[:400]}')
            error = f'{error[:300]} | --user: {user_error[:200]}'
        hint = _manual_update_hint(service_name)
    reason = _no_worker_text() + (error[:400] if error else '') + hint
    log(reason)
    _fail('error', reason)
    return False


# ----- the update itself -----


def _parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument('--old-sha', default='')
    parser.add_argument('--old-version', default='')
    parser.add_argument('--target', default='')
    parser.add_argument('--port', default=os.getenv('NAOTA_PORT', '7777'))
    parser.add_argument(
        '--server-pid',
        type=int,
        default=0,
        help='PID server đang chạy (để chế độ nohup kill đúng tiến trình)',
    )
    parser.add_argument(
        '--systemd-worker',
        action='store_true',
        help='Updater đã được tách khỏi cgroup của NAOSO',
    )
    parser.add_argument(
        '--restart-by-signal',
        action='store_true',
        help="Worker under the user's systemd: restart the service by signal, not systemctl",
    )
    parser.add_argument('--dry-run', action='store_true')
    return parser.parse_args()


def _settle_backup(stash_oid, restored, note):
    """Once the server runs, drop the applied backup; if it cannot be dropped, say it remains."""
    if not (stash_oid and restored):
        return note
    if drop_update_stash(stash_oid, restored):
        us.write_state({'stashed': False})
        return note
    return _still_stashed(stash_oid)


def _stash_refused(a, mode, stash_error, runtime_saved):
    log(stash_error)
    put_back_runtime_state(runtime_saved)
    start_server(mode, a.port)
    suffix = ''
    if not poll_health(a.port, 60):
        suffix = _say(' Server cũ chưa lên lại.', ' The old server has not come back up.')
    _fail('error', stash_error + suffix)
    return 1


def _merge_failed(a, mode, pull, tree_safe, stash_oid, runtime_saved):
    git_error = '\n'.join(part for part in (pull.stdout, pull.stderr) if part)
    log('Hợp nhất bản phát hành LỖI:\n' + git_error)
    if not tree_safe:
        if stash_oid:
            short = stash_oid[:12]
            note = _say(
                'Không xác nhận được cây Git an toàn. Kiểm tra git status và update.log trước khi '
                f'khởi động lại; bản sao sửa đổi {short} vẫn trong git stash.',
                'Could not confirm the Git tree is safe. Check git status and update.log before '
                f'restarting; the copy of your changes {short} is still in git stash.',
            )
        else:
            note = _say(
                'Không xác nhận được cây Git an toàn. '
                'Kiểm tra git status và update.log trước khi khởi động lại.',
                'Could not confirm the Git tree is safe. '
                'Check git status and update.log before restarting.',
            )
        put_back_runtime_state(runtime_saved)
        _fail('pull_failed', note)
        return 1
    backup_note = ''
    if stash_oid:
        short = stash_oid[:12]
        restored, restore_error = restore_local_changes(stash_oid)
        if restored and drop_update_stash(stash_oid, restored):
            us.write_state({'stashed': False})
        elif restored:
            backup_note = _say(
                f' Đã áp lại sửa đổi, nhưng bản sao {short} vẫn trong git stash.',
                f' Your changes were reapplied, but the copy {short} is still in git stash.',
            )
        else:
            backup_note = _say(
                f' Chưa khôi phục được sửa đổi; bản sao {short} vẫn trong git stash: {restore_error}',
                f' Could not restore your changes; the copy {short} is still in git stash: '
                f'{restore_error}',
            )
    put_back_runtime_state(runtime_saved)
    # The merge was aborted or the fetch failed: make sure the old server really is back.
    start_server(mode, a.port)
    down_note = ''
    if not poll_health(a.port, 60):
        down_note = _say(
            ' Server cũ CŨNG chưa lên lại - mở NAOSO bằng tay để chạy tiếp.',
            ' The old server has NOT come back up either - start NAOSO by hand to continue.',
        )
    diagnosis = chan_doan_pull_hong(git_error, merge_aborted=tree_safe)
    log('Chẩn đoán: ' + (diagnosis or '(không nhận ra nguyên nhân quen thuộc)'))
    if diagnosis:
        summary = diagnosis + _say(' (chi tiết trong update.log)', ' (details in update.log)')
    else:
        raw = git_error or _say('Không hợp nhất được bản phát hành', 'Could not merge the release')
        summary = raw.strip()[:400]
    _fail('pull_failed', summary + backup_note + down_note)
    return 1


def _roll_back(a, mode, cause, backup, runtime_saved, new_pip):
    """Return to the old commit and start it. `backup` is (stash oid, restored, note)."""
    stash_oid, stash_restored, stash_note = backup
    if not a.old_sha:
        failed = (
            _say(f'Bản mới lỗi ({cause}). ', f'The new version failed ({cause}). ') if cause else ''
        )
        nothing = _say('Không có commit cũ để lùi. ', 'There is no old commit to roll back to. ')
        _fail(
            'rollback_failed', failed + nothing + (_still_stashed(stash_oid) if stash_oid else '')
        )
        return 1
    # From here every step CHECKS its exit code. None did before, so a broken rollback only told the
    # user "see update.log": useless on Windows and Docker, where nobody knows where that log is.
    # Worse, nobody could tell whether the code was the OLD release or still the broken NEW one,
    # and those two cases need completely different fixes.
    problems = []
    reset = run(['git', 'reset', '--hard', a.old_sha])
    head = _head_hien_tai()
    back_on_old = reset.returncode == 0 and head.startswith(a.old_sha[:7])
    if not back_on_old:
        # The worst case here: the code is still the broken new release, so every restart fails
        # the same way. Say it plainly, with the command that fixes it.
        shown = head[:7] or '?'
        old = a.old_sha[:12]
        problems.append(
            _say(
                f'lùi mã nguồn KHÔNG thành (git reset rc={reset.returncode}, HEAD={shown}). '
                f'Mã nguồn vẫn là bản mới đang lỗi. Chạy tay: git reset --hard {old}',
                f'rolling back the code FAILED (git reset rc={reset.returncode}, HEAD={shown}). '
                f'The code is still the broken new version. Run by hand: git reset --hard {old}',
            )
        )
    # The reset also wiped the edits re-applied on the new release: apply the backup again, but
    # only once we really are on the old commit.
    if stash_oid:
        stash_restored = False
        if not back_on_old:
            stash_note = _still_stashed(stash_oid)
        else:
            stash_restored, restore_error = restore_local_changes(stash_oid)
            stash_note = ''
            if not stash_restored:
                short = stash_oid[:12]
                stash_note = _say(
                    f'Chưa khôi phục được sửa đổi sau rollback; bản sao {short} vẫn trong '
                    f'git stash: {restore_error}',
                    f'Could not restore your changes after rollback; the copy {short} is still '
                    f'in git stash: {restore_error}',
                )
    put_back_runtime_state(runtime_saved)
    if pip_install().returncode != 0:
        problems.append(
            _say(
                'cài lại thư viện cho bản cũ thất bại - '
                'kiểm tra mạng rồi chạy lại: pip install -r requirements.txt',
                'reinstalling libraries for the old version failed - '
                'check the network, then run: pip install -r requirements.txt',
            )
        )
    # The new release may be half up (a process exists but /health fails): stop it for good before
    # starting the old one, or nohup binds the port twice. Harmless on Windows and systemd.
    stop_server(mode, 0, a.port)
    time.sleep(2)
    start_server(mode, a.port)
    if poll_health(a.port, 90):
        stash_note = _settle_backup(stash_oid, stash_restored, stash_note)
        if stash_note:
            prefix = _say('Bản cũ đã chạy lại nhưng ', 'The old version is running again, but ')
            _fail('rollback_failed', prefix + stash_note)
            return 1
        if cause:
            outcome = _say(
                f'Bản mới không khởi động được ({cause}), đã tự quay về bản cũ.',
                f'The new version did not start ({cause}), so NAOSO rolled back to the old one.',
            )
        else:
            outcome = _say(
                'Bản mới lỗi, đã tự quay về bản cũ.',
                'The new version failed, so NAOSO rolled back to the old one.',
            )
        _fail('rolled_back', outcome, phase='done')
        return 0
    if new_pip.returncode != 0:
        problems.append(
            _say(
                'bản mới cũng không cài nổi thư viện, '
                'nên nhiều khả năng lỗi nằm ở môi trường chứ không ở mã nguồn',
                'the new version could not install its libraries either, '
                'so the problem is most likely the environment rather than the code',
            )
        )
    if stash_note:
        problems.append(stash_note)
    if cause:
        headline = _say(
            f'Bản mới lỗi ({cause}) và bản cũ cũng chưa lên. ',
            f'The new version failed ({cause}) and the old one has not come up either. ',
        )
    else:
        headline = _say(
            'Bản mới lỗi và bản cũ cũng chưa lên. ',
            'The new version failed and the old one has not come up either. ',
        )
    if problems:
        details = '; '.join(problems)
    else:
        details = _say(
            'Mã nguồn đã lùi đúng và thư viện cài xong, '
            'nhưng server vẫn không lên - nhiều khả năng cổng đang bị tiến trình khác giữ.',
            'The code rolled back correctly and the libraries installed, '
            'but the server still does not start - most likely another process holds the port.',
        )
    _fail('rollback_failed', headline + details)
    return 1


def _update(a, mode):
    target = a.target or None
    us.write_state(
        {
            'phase': 'preparing',
            'started_at': _timestamp(),
            'finished_at': None,
            'result': None,
            'error': None,
            'cause': None,
            'old_sha': a.old_sha,
            'old_version': a.old_version,
            'target_version': target,
            'stashed': False,
        }
    )
    log(f'Chế độ restart: {mode}')
    log('Dừng server cũ…')
    stop_server(mode, a.server_pid, a.port)
    time.sleep(2)

    us.write_state({'phase': 'pulling'})
    runtime_saved = set_aside_runtime_state()
    stash_oid, stash_error = stash_local_changes()
    if stash_error:
        return _stash_refused(a, mode, stash_error, runtime_saved)
    if stash_oid:
        us.write_state({'stashed': True})
    pull, tree_safe = merge_release()
    if pull.returncode != 0:
        return _merge_failed(a, mode, pull, tree_safe, stash_oid, runtime_saved)

    stash_restored, stash_note = False, ''
    if stash_oid:
        stash_restored, restore_error = restore_local_changes(stash_oid)
        if stash_restored:
            log('Đã áp lại sửa đổi cục bộ; giữ bản sao tới khi bản mới chạy ổn.')
        else:
            short = stash_oid[:12]
            stash_note = _say(
                f'Sửa đổi cục bộ chưa khôi phục được trên bản mới; bản sao {short} vẫn trong '
                f'git stash: {restore_error}',
                f'Local changes could not be restored on the new version; the copy {short} is '
                f'still in git stash: {restore_error}',
            )
            log(stash_note)
    put_back_runtime_state(runtime_saved)

    us.write_state({'phase': 'installing'})
    log('Cài thư viện…')
    new_pip = pip_install()

    us.write_state({'phase': 'restarting'})
    log('Khởi động bản mới…')
    log_mark = mark_server_logs()
    start_server(mode, a.port)

    us.write_state({'phase': 'health_check'})
    log('Kiểm tra sức khoẻ…')
    healthy = poll_health(a.port, 90)
    current = read_current_version()
    verdict = us.update_outcome(healthy, current, a.old_version, target)
    log(f'health={healthy} current={current} → {verdict}')

    if verdict == 'success':
        us.record_boot_version(current)
        stash_note = _settle_backup(stash_oid, stash_restored, stash_note)
        if stash_note:
            _fail('error', stash_note, phase='done')
            return 1
        us.write_state({'phase': 'done', 'result': 'success', 'finished_at': _timestamp()})
        return 0
    if verdict == 'version_mismatch':
        stash_note = _settle_backup(stash_oid, stash_restored, stash_note)
        diagnosis = chan_doan_pull(pull.stdout or '')
        log('Phiên bản không đổi. Chẩn đoán: ' + diagnosis)
        message = _say(
            f'Vẫn đang chạy {current}, chưa lên {target}. {diagnosis} {stash_note}',
            f'Still running {current}, not yet {target}. {diagnosis} {stash_note}',
        )
        _fail('error', message, phase='done')
        return 1

    # need_rollback. Read the failed start's output first: starting the old release below rotates
    # or appends to the very same log.
    cause = record_startup_failure(mode, log_mark)
    log('Bản mới KHÔNG lên được → tự lùi về bản cũ…')
    us.write_state({'phase': 'rolling_back', 'cause': cause or None})
    backup = (stash_oid, stash_restored, stash_note)
    return _roll_back(a, mode, cause, backup, runtime_saved, new_pip)


def main():
    a = _parse_args()
    if a.dry_run:
        remote, branch = release_source()
        plan = [
            'stop',
            f'fetch({remote}/{branch}) + merge(stash nếu bẩn)',
            'pip',
            'start',
            f'health({a.port})',
            f"rollback(reset {a.old_sha or '?'}) nếu không lên",
        ]
        print('PLAN: ' + ' -> '.join(plan))
        return 0
    mode = service_mode()
    if mode == 'systemd' and not a.systemd_worker:
        try:
            return 0 if _launch_systemd_worker(a) else 1
        except Exception as exc:
            # Whatever goes wrong, the update must end on screen; a dead launcher used to leave the
            # screen on "preparing" for ever.
            reason = _no_worker_text() + f'{type(exc).__name__}: {exc}'[:400]
            log(reason)
            _fail('error', reason)
            return 1
    if mode == 'systemd' and a.restart_by_signal:
        mode = 'systemd-signal'
    return _update(a, mode)


if __name__ == '__main__':
    sys.exit(main())
