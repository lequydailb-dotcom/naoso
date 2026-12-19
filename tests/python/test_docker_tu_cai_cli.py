"""At boot, the Docker container installs Antigravity CLI and Grok Build by itself.

Run: python tests/run.py docker_tu_cai_cli   (no network: a fake `curl` sits first on PATH)

Background: claude and codex ship inside the image, but agy and grok come only from Google's and
xAI's own install scripts, so a public image cannot carry them. Docker users used to get a "CLI not
installed" card plus a command to type, and someone deploying through Hostinger has nowhere to type
it. So the entrypoint now installs both in the background while the server boots.

What this file pins down:
  1. The server command starts at once; the installs happen in the background.
  2. Both CLIs get installed and their state files say "ok". A CLI that is already there is not
     touched. A download that fails says "failed", and the next boot tries again.
  3. NAOTA_AUTO_INSTALL_CLIS=0 turns the whole thing off.
  4. The Models page reads the states back: "installing", "failed", "ok". An "installing" that
     never finishes turns into "failed", and outside Docker (no state folder) the answer is "".
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

failures = []


def expect(name, cond, detail=''):
    note = '' if cond else f'  [{detail!r}]'
    print(f"{'ok  ' if cond else 'FAIL'} {name}{note}")
    if not cond:
        failures.append(name)


ENTRYPOINT = ROOT / 'docker' / 'entrypoint.sh'
CLIS = ('agy', 'grok')
FINISHED = ('ok', 'failed')
STATE_FOLDER = '.cli-auto-install'


def fake_installer(folder, name):
    """The one-line "install script" the fake curl hands out: drop an executable `name` into
    $HOME/folder."""
    target = f'"$HOME/{folder}/{name}"'
    return (
        f'mkdir -p "$HOME/{folder}" && printf "#!/bin/sh\\necho {name}\\n" > {target}'
        f' && chmod +x {target}'
    )


# Plays `curl`: the URL is the last argument; it prints the matching vendor's tiny installer, logs
# the URL, or fails on purpose when FAIL_AGY is set.
FAKE_CURL = '\n'.join(
    (
        '#!/bin/sh',
        'for arg in "$@"; do target="$arg"; done',
        'case "$target" in',
        '  *antigravity.google*)',
        '    [ -n "$FAIL_AGY" ] && exit 22',
        f"    echo '{fake_installer('.local/bin', 'agy')}' ;;",
        f"  *x.ai*) echo '{fake_installer('.grok/bin', 'grok')}' ;;",
        '  *) exit 6 ;;',
        'esac',
        'echo "$target" >> "$CURL_LOG"',
        '',
    )
)


def isolated_path(fake_bin):
    """A PATH holding ONLY the fake curl and a few basic system tools. Otherwise a developer box
    with the real agy or grok on PATH would look "already installed" and skip the very thing
    under test."""
    found = filter(None, map(shutil.which, ('sh', 'bash', 'mkdir', 'date')))
    folders = [str(fake_bin), *(str(Path(tool).parent) for tool in found), '/usr/bin', '/bin']
    return os.pathsep.join(dict.fromkeys(folders))


def boot(workdir, **extra_env):
    """Run the entrypoint once around a trivial server command.

    Returns (result, seconds taken, home, state folder)."""
    root = Path(workdir)
    home, persisted, fake_bin = root / 'home', root / 'data' / 'home', root / 'fakebin'
    home.mkdir(parents=True, exist_ok=True)
    fake_bin.mkdir(exist_ok=True)
    curl = fake_bin / 'curl'
    curl.write_text(FAKE_CURL, newline='\n')
    curl.chmod(0o755)
    env = {
        **os.environ,
        'HOME': str(home),
        'NAOTA_HOME_PERSIST': str(persisted),
        'PATH': isolated_path(fake_bin),
        'CURL_LOG': str(root / 'curl.log'),
        **extra_env,
    }
    command = ['sh', str(ENTRYPOINT), 'sh', '-c', 'echo SERVER_UP']
    begin = time.monotonic()
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
    return result, time.monotonic() - begin, home, persisted / STATE_FOLDER


def read_state(state_dir, name):
    """The first word of a CLI's state file; '' when the file is missing or blank."""
    path = state_dir / name
    words = path.read_text().split() if path.exists() else []
    return words[0] if words else ''


def wait_finished(state_dir, names, timeout=20):
    give_up = time.monotonic() + timeout
    while True:
        states = {name: read_state(state_dir, name) for name in names}
        if set(states.values()) <= set(FINISHED) or time.monotonic() >= give_up:
            return states
        time.sleep(0.2)


def downloads_logged(workdir):
    return len(Path(workdir, 'curl.log').read_text().splitlines())


def check_normal_boot():
    with TemporaryDirectory() as workdir:
        result, seconds, home, state_dir = boot(workdir)
        expect(
            'the server command runs right away',
            result.returncode == 0 and 'SERVER_UP' in result.stdout,
            result.stderr,
        )
        expect('booting does not wait for the downloads', seconds < 5, seconds)
        states = wait_finished(state_dir, CLIS)
        expect('both CLIs installed, state ok', states == dict.fromkeys(CLIS, 'ok'), states)
        expect(
            'agy lands in ~/.local/bin, grok in ~/.grok/bin (both linked into the volume)',
            all((home / rel).is_file() for rel in ('.local/bin/agy', '.grok/bin/grok')),
        )
        first_count = downloads_logged(workdir)
        boot(workdir)
        wait_finished(state_dir, CLIS)
        time.sleep(0.5)  # a second download, if any, would have been logged by now
        expect(
            'next boot: already installed, nothing downloaded again',
            downloads_logged(workdir) == first_count,
        )


def check_failed_download():
    with TemporaryDirectory() as workdir:
        state_dir = boot(workdir, FAIL_AGY='1')[3]
        states = wait_finished(state_dir, CLIS)
        expect(
            'a failed download says failed, the other CLI still installs',
            states == {'agy': 'failed', 'grok': 'ok'},
            states,
        )
        expect('the installer output is kept for support', (state_dir / 'install.log').is_file())


def check_switched_off():
    with TemporaryDirectory() as workdir:
        result, _, _, state_dir = boot(workdir, NAOTA_AUTO_INSTALL_CLIS='0')
        time.sleep(1)  # leave time for a background install that should not exist
        nothing_left = not state_dir.exists() and not Path(workdir, 'curl.log').exists()
        expect(
            'NAOTA_AUTO_INSTALL_CLIS=0: nothing installed, no state written',
            result.returncode == 0 and nothing_left,
        )


def check_models_page_states():
    """What the Models page reads back from the state folder."""
    with TemporaryDirectory() as persisted:
        os.environ['NAOTA_HOME_PERSIST'] = persisted
        import cli_autoinstall

        state = cli_autoinstall.state
        expect('no state folder (not Docker): nothing to say', state('agy') == '')
        folder = Path(persisted, STATE_FOLDER)
        folder.mkdir()

        def write(name, text):
            (folder / name).write_text(text)

        now = int(time.time())
        write('agy', f'installing {now}\n')
        write('grok', f'installing {now - cli_autoinstall.STUCK_AFTER_S - 5}\n')
        expect('fresh install in progress reads installing', state('agy') == 'installing')
        expect('an install that never finished turns into failed', state('grok') == 'failed')
        write('agy', 'ok 1\n')
        write('grok', 'failed 1\n')
        expect(
            'ok and failed read as written',
            (state('agy'), state('grok')) == ('ok', 'failed'),
        )
        write('agy', '')
        expect('an empty or garbled file says nothing', state('agy') == '')
        expect(
            'the log path points into the state folder',
            cli_autoinstall.log_path().startswith(persisted),
        )


posix_ready = os.name != 'nt' and all(map(shutil.which, ('sh', 'bash')))
if posix_ready:
    for scenario in (check_normal_boot, check_failed_download, check_switched_off):
        scenario()
else:
    print('ok   (entrypoint part skipped: POSIX script, the image is Linux)')
check_models_page_states()

if failures:
    print(f'\nĐỎ {len(failures)} mục: ' + ', '.join(failures))
    raise SystemExit(1)
print('\nTất cả xanh.')
