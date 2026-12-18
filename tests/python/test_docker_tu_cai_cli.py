"""The Docker container installs Antigravity CLI and Grok Build on its own when it boots.

    python tests/run.py docker_tu_cai_cli     (no network: `curl` is a fake placed on PATH)

Why: the image ships claude and codex, but agy and grok are only available through Google's and
xAI's own install scripts, so they cannot be baked into a public image. Docker users used to see
a "CLI not installed" card with a command to type, and people deploying through Hostinger have no
place to type it. The entrypoint now installs both in the background at boot.

Locked in here:
  1. The server command still starts immediately (installing runs in the background).
  2. Both CLIs get installed and their state files read "ok"; a CLI already present is left
     alone; a failed download reads "failed" (and the next boot tries again).
  3. NAOTA_AUTO_INSTALL_CLIS=0 switches all of it off.
  4. The Models page reads those states: "installing", "failed", "ok"; a stuck "installing"
     becomes "failed"; outside Docker (no state folder) the answer is "".
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_failures = []


def expect(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{detail!r}]'))
    if not cond:
        _failures.append(name)


ENTRYPOINT = ROOT / 'docker' / 'entrypoint.sh'
CLIS = ('agy', 'grok')
FINISHED = ('ok', 'failed')

# Stand-in for `curl`: prints a tiny "installer" for each vendor URL, or fails when told to.
FAKE_CURL = r"""#!/bin/sh
for a in "$@"; do url="$a"; done
case "$url" in
  *antigravity.google*)
    [ -n "$FAIL_AGY" ] && exit 22
    echo 'mkdir -p "$HOME/.local/bin" && printf "#!/bin/sh\necho agy\n" > "$HOME/.local/bin/agy" && chmod +x "$HOME/.local/bin/agy"' ;;
  *x.ai*)
    echo 'mkdir -p "$HOME/.grok/bin" && printf "#!/bin/sh\necho grok\n" > "$HOME/.grok/bin/grok" && chmod +x "$HOME/.grok/bin/grok"' ;;
  *) exit 6 ;;
esac
echo "$url" >> "$CURL_LOG"
"""


def isolated_path(fake_bin):
    """PATH with ONLY the fake curl and basic system tools. A developer machine with the real agy
    or grok on PATH would otherwise count as "already installed" and skip what is under test."""
    tool_dirs = [
        str(Path(shutil.which(tool)).parent)
        for tool in ('sh', 'bash', 'mkdir', 'date')
        if shutil.which(tool)
    ]
    return os.pathsep.join(dict.fromkeys([str(fake_bin), *tool_dirs, '/usr/bin', '/bin']))


def boot(workdir, **extra_env):
    """Run the entrypoint once with a trivial server command; return (result, seconds, home, state dir)."""
    workdir = Path(workdir)
    home = workdir / 'home'
    persisted_home = workdir / 'data' / 'home'
    fake_bin = workdir / 'fakebin'
    home.mkdir(parents=True, exist_ok=True)
    fake_bin.mkdir(exist_ok=True)
    fake_curl = fake_bin / 'curl'
    fake_curl.write_text(FAKE_CURL, newline='\n')
    fake_curl.chmod(0o755)
    env = dict(
        os.environ,
        HOME=str(home),
        NAOTA_HOME_PERSIST=str(persisted_home),
        PATH=isolated_path(fake_bin),
        CURL_LOG=str(workdir / 'curl.log'),
        **extra_env,
    )
    started = time.monotonic()
    result = subprocess.run(
        ['sh', str(ENTRYPOINT), 'sh', '-c', 'echo SERVER_UP'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result, time.monotonic() - started, home, persisted_home / '.cli-auto-install'


def read_state(state_dir, name):
    """First word of a CLI's state file, or '' when the file is missing or empty."""
    state_file = state_dir / name
    if not state_file.exists():
        return ''
    return (state_file.read_text().split() or [''])[0]


def wait_finished(state_dir, names, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        states = {name: read_state(state_dir, name) for name in names}
        if all(value in FINISHED for value in states.values()):
            return states
        time.sleep(0.2)
    return states


def downloads_logged(workdir):
    return len((Path(workdir) / 'curl.log').read_text().splitlines())


def check_normal_boot():
    with tempfile.TemporaryDirectory() as workdir:
        result, seconds, home, state_dir = boot(workdir)
        expect(
            'the server command runs right away',
            result.returncode == 0 and 'SERVER_UP' in result.stdout,
            result.stderr,
        )
        expect('booting does not wait for the downloads', seconds < 5, seconds)
        states = wait_finished(state_dir, CLIS)
        expect('both CLIs installed, state ok', states == {'agy': 'ok', 'grok': 'ok'}, states)
        expect(
            'agy lands in ~/.local/bin, grok in ~/.grok/bin (both linked into the volume)',
            (home / '.local' / 'bin' / 'agy').is_file()
            and (home / '.grok' / 'bin' / 'grok').is_file(),
        )
        downloads_after_first_boot = downloads_logged(workdir)
        boot(workdir)
        wait_finished(state_dir, CLIS)
        time.sleep(0.5)
        expect(
            'next boot: already installed, nothing downloaded again',
            downloads_logged(workdir) == downloads_after_first_boot,
        )


def check_failed_download():
    with tempfile.TemporaryDirectory() as workdir:
        _, _, _, state_dir = boot(workdir, FAIL_AGY='1')
        states = wait_finished(state_dir, CLIS)
        expect(
            'a failed download says failed, the other CLI still installs',
            states == {'agy': 'failed', 'grok': 'ok'},
            states,
        )
        expect('the installer output is kept for support', (state_dir / 'install.log').is_file())


def check_switched_off():
    with tempfile.TemporaryDirectory() as workdir:
        result, _, _, state_dir = boot(workdir, NAOTA_AUTO_INSTALL_CLIS='0')
        time.sleep(1)
        expect(
            'NAOTA_AUTO_INSTALL_CLIS=0: nothing installed, no state written',
            result.returncode == 0
            and not state_dir.exists()
            and not (Path(workdir) / 'curl.log').exists(),
        )


def check_models_page_states():
    """What the Models page reads back from the state folder."""
    with tempfile.TemporaryDirectory() as persisted:
        os.environ['NAOTA_HOME_PERSIST'] = persisted
        import cli_autoinstall as ca

        expect('no state folder (not Docker): nothing to say', ca.state('agy') == '')
        state_dir = Path(persisted) / '.cli-auto-install'
        state_dir.mkdir()
        now = int(time.time())
        (state_dir / 'agy').write_text(f'installing {now}\n')
        (state_dir / 'grok').write_text(f'installing {now - ca.STUCK_AFTER_S - 5}\n')
        expect('fresh install in progress reads installing', ca.state('agy') == 'installing')
        expect('an install that never finished turns into failed', ca.state('grok') == 'failed')
        (state_dir / 'agy').write_text('ok 1\n')
        (state_dir / 'grok').write_text('failed 1\n')
        expect(
            'ok and failed read as written',
            ca.state('agy') == 'ok' and ca.state('grok') == 'failed',
        )
        (state_dir / 'agy').write_text('')
        expect('an empty or garbled file says nothing', ca.state('agy') == '')
        expect('the log path points into the state folder', ca.log_path().startswith(persisted))


if os.name == 'nt' or not (shutil.which('sh') and shutil.which('bash')):
    print('ok   (entrypoint part skipped: POSIX script, the image is Linux)')
else:
    check_normal_boot()
    check_failed_download()
    check_switched_off()
check_models_page_states()

print()
if _failures:
    print(f'ĐỎ {len(_failures)} mục: ' + ', '.join(_failures))
    sys.exit(1)
print('Tất cả xanh.')
