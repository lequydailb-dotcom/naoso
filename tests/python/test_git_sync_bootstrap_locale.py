"""Regression: the first sync into a completely EMPTY remote must survive git speaking Vietnamese.

The real bug: _sync_brains_locked spotted an empty repo by the English text
"couldn't find remote ref". Git translates its messages, though. On a macOS machine whose system
language is Vietnamese, libintl (Homebrew git) reads AppleLanguages EVEN WITH an empty locale
env, so stderr said "không thể tìm thấy tham chiếu máy chủ main" and the first sync into a fresh
GitHub repo FAILED at fetch. The fix: _git() pins LC_ALL/LANG/LANGUAGE=C for the git subprocess
only (see _git_env).

Two layers: (1) inspect the env _git hands the subprocess, which bites on EVERY machine and CI;
(2) end to end, bootstrap an empty bare repo under a Vietnamese locale env. That reproduces the
real bug where a vi catalog exists (a macOS dev box) and passes trivially on CI without one.

Run with:
    python tests/run.py bootstrap_locale
Needs git on PATH. No real network.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path, see tests/python/_paths.py)
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import git_brain as gb  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


if not gb.has_git():
    print('SKIP: máy không có git')
    sys.exit(0)

LOCALE_VARS = ('LC_ALL', 'LANG', 'LANGUAGE')


def locale_snapshot():
    return {name: os.environ.get(name) for name in LOCALE_VARS}


def restore_env(saved):
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


# Layer 1: _git hands git a C locale (guards every machine, English CI included).
captured = {}
real_run = gb.subprocess.run


def recording_run(cmd, **kwargs):
    captured['env'] = kwargs.get('env')
    return real_run(cmd, **kwargs)


gb.subprocess.run = recording_run
try:
    gb._git(tempfile.gettempdir(), 'version')
finally:
    gb.subprocess.run = real_run

git_env = captured.get('env')
check('_git gives the subprocess its own env', isinstance(git_env, dict))


def pinned_to_c(var):
    return bool(git_env) and git_env.get(var) == 'C'


check('_git forces LC_ALL=C', pinned_to_c('LC_ALL'))
check('_git forces LANG=C', pinned_to_c('LANG'))
check('_git forces LANGUAGE=C', pinned_to_c('LANGUAGE'))

# Measure for REAL that the app's own env is untouched (an old version wrote `... or True`).
app_env_before = locale_snapshot()
gb._git(tempfile.gettempdir(), 'version')
check('the app keeps its locale (only the subprocess changes)', locale_snapshot() == app_env_before)

# Layer 2: end to end, bootstrap into an EMPTY bare repo under a Vietnamese locale.
workdir = Path(tempfile.mkdtemp(prefix='nt-bootloc-')).resolve()
remote = workdir / 'remote.git'
subprocess.run(['git', 'init', '--bare', str(remote)], capture_output=True)
remote_url = 'file:///' + str(remote).replace('\\', '/').lstrip('/')
TOKEN = 'x'  # file:// ignores the token, but sync_brains wants a non-empty one

brains_dir = workdir / 'brains'
mirror_dir = workdir / 'mirror'
trash_dir = workdir / 'trash'
brain_a = brains_dir / 'Brain A'
brain_a.mkdir(parents=True)
(brain_a / 'note.md').write_text('xin chào', encoding='utf-8')


def sync():
    return gb.sync_brains(
        str(brains_dir),
        str(mirror_dir),
        remote_url,
        TOKEN,
        'main',
        trash_dir=str(trash_dir),
        protected_names={'Brain Default'},
    )


def remote_files():
    listing = gb._git(str(remote), 'ls-tree', '-r', '--name-only', 'main')
    return listing.stdout or ''


# Pretend to be a Vietnamese machine: LANG and LANGUAGE point at vi and LC_ALL is unset. That is
# the exact bug condition; a preset LC_ALL makes macOS libintl IGNORE AppleLanguages and the bug
# would not show. The env is restored afterwards so the rest of the test runs normally.
saved_env = locale_snapshot()
os.environ['LANG'] = 'vi_VN.UTF-8'
os.environ['LANGUAGE'] = 'vi_VN.UTF-8:vi'
os.environ.pop('LC_ALL', None)
try:
    first = sync()
finally:
    restore_env(saved_env)

check('empty-repo bootstrap: ok', bool(first.get('ok')))
check('empty-repo bootstrap: pushed', bool(first.get('pushed')))
check('empty-repo bootstrap: no error', not first.get('error'))
main_ref = gb._git(str(remote), 'rev-parse', 'refs/heads/main')
remote_head = main_ref.stdout.strip()
check(
    'the remote has a main branch after bootstrap',
    main_ref.returncode == 0 and len(remote_head) == 40,
)
check('the brain file is in the remote tree', 'Brain A/note.md' in remote_files())
mirror_head = gb._git(str(mirror_dir), 'rev-parse', 'HEAD').stdout.strip()
check('the mirror HEAD equals remote main', mirror_head == remote_head)

# Layer 3: the usual path still works, a second sync while the remote already has main.
(brain_a / 'note2.md').write_text('lần hai', encoding='utf-8')
second = sync()
check(
    'second sync (remote has the ref): ok and pushed',
    bool(second.get('ok')) and bool(second.get('pushed')),
)
check('the new file reaches the remote on the second sync', 'Brain A/note2.md' in remote_files())

print()
print('TẤT CẢ PASS' if not failed_checks else f'{len(failed_checks)} FAIL: {failed_checks}')
sys.exit(1 if failed_checks else 0)
