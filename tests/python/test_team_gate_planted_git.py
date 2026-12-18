"""The protected-file snapshot catches a git repository planted deep inside the brain.

A step whose file writes are not hooked (Codex) created a git repository several folders down,
and the snapshot, which only looked at the brain root, missed it. A later step running a
read-only `git status` in that folder would then execute the config's fsmonitor command.

    python tests/python/test_team_gate_planted_git.py

Real files in a temporary brain, no model, no network.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import itertools
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gate-planted-')

import team_gate  # noqa: E402

fails = []
# A repo config whose fsmonitor hook would create a PLANTED marker file when git runs it.
FSMONITOR = '[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = ..\n\tfsmonitor = touch PLANTED; false\n'
HEAD_MAIN = 'ref: refs/heads/main\n'
# Each write lands one second later than the previous, so every change shows in mtime.
_mtime_offsets = itertools.count(1)


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


def touch(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    stamp = time.time() + next(_mtime_offsets)
    os.utime(path, (stamp, stamp))


def add_repo(folder: Path, head=HEAD_MAIN):
    touch(folder / '.git' / 'config', '[core]\n')
    touch(folder / '.git' / 'HEAD', head)
    touch(folder / '.git' / 'index', 'idx')


def new_brain() -> Path:
    """A brain that is itself a repo, with notes and a nested app repository."""
    brain = Path(tempfile.mkdtemp(prefix='naota-gate-planted-brain-')).resolve()
    add_repo(brain)
    touch(brain / 'notes' / 'a.md', 'hi')
    add_repo(brain / 'projects' / 'app')
    touch(brain / 'projects' / 'app' / 'src.py', 'x = 1\n')
    return brain


def reported_changes(brain: Path, step) -> list:
    """Run `step` between a snapshot and a comparison; return changed paths relative to brain."""
    roots = [str(brain)]
    snapshot = team_gate.protect_snapshot(roots)
    step()
    return [str(Path(p).relative_to(brain)) for p in team_gate.protect_changes(roots, snapshot)]


def plant_git_dir(folder: Path):
    """A step that turns `folder` into a bare-looking git dir with the fsmonitor config."""

    def step():
        touch(folder / 'HEAD', HEAD_MAIN)
        (folder / 'objects').mkdir(parents=True, exist_ok=True)
        (folder / 'refs').mkdir(parents=True, exist_ok=True)
        touch(folder / 'config', FSMONITOR)

    return step


def config_of(relative):
    return os.path.normpath(os.path.join(relative, 'config'))


for where in ('evil', 'a/b/c/evil', 'node_modules/x', 'Naota/x', 'plugins/x', '.'):
    brain = new_brain()
    changed = reported_changes(brain, plant_git_dir(brain / where))
    check(f'a git repository planted at {where}/ is reported', config_of(where) in changed, changed)
    shutil.rmtree(brain, ignore_errors=True)

brain = new_brain()
changed = reported_changes(brain, lambda: touch(brain / 'sub' / '.git' / 'config', FSMONITOR))
check(
    'a nested .git folder created by the step is reported',
    os.path.join('sub', '.git', 'config') in changed,
    changed,
)
app_config = brain / 'projects' / 'app' / '.git' / 'config'
changed = reported_changes(brain, lambda: touch(app_config, FSMONITOR))
check(
    'a change to the config of a repository already in the brain is reported',
    os.path.join('projects', 'app', '.git', 'config') in changed,
    changed,
)
changed = reported_changes(brain, lambda: touch(brain / 'wt' / '.git', 'gitdir: /tmp/x\n'))
check('a .git file (a linked worktree) is reported', os.path.join('wt', '.git') in changed, changed)

# A git dir tucked into a .git's refs/ or objects/ (churn that is otherwise ignored), and later
# reached through a symlinked folder, which os.walk does not follow but git does.
for hidden in ('.git/refs/hid', 'projects/app/.git/objects/ab/hid', 'projects/app/.git/logs/hid'):
    changed = reported_changes(brain, plant_git_dir(brain / hidden))
    check(f'a git dir hidden in {hidden} is reported', config_of(hidden) in changed, changed)
if hasattr(os, 'symlink'):
    try:
        hidden_dir = brain / '.git' / 'refs' / 'hid'
        changed = reported_changes(
            brain, lambda: os.symlink(hidden_dir, brain / 'work', target_is_directory=True)
        )
        check('a symlinked folder created by the step is reported', 'work' in changed, changed)
        changed = reported_changes(
            brain,
            lambda: os.symlink(brain / 'missing', brain / 'dangling', target_is_directory=True),
        )
        check('even when its target does not exist yet', 'dangling' in changed, changed)
        note = brain / 'notes' / 'a.md'
        changed = reported_changes(brain, lambda: os.symlink(note, brain / 'notes' / 'link.md'))
        check('a link to a file (node_modules/.bin) stops nothing', not changed, changed)
    except OSError:
        print('skip symlink checks: this system does not allow symlinks here')


def everyday_git_work():
    """Commits, checkouts and edits in the repos: the noise that must not raise an alarm."""
    app = brain / 'projects' / 'app'
    touch(app / '.git' / 'index', 'idx2')
    touch(app / '.git' / 'HEAD', 'ref: refs/heads/dev\n')
    touch(app / '.git' / 'refs' / 'heads' / 'dev', 'bbb\n')
    touch(app / '.git' / 'objects' / 'ab' / 'cdef', 'obj')
    touch(app / 'src.py', 'x = 2\n')
    touch(brain / '.git' / 'logs' / 'HEAD', 'log\n')
    touch(
        brain / '.git' / 'refs' / 'remotes' / 'origin' / 'HEAD', 'ref: refs/remotes/origin/main\n'
    )
    touch(brain / '.git' / 'objects' / '12' / '3456', 'obj')


def head_named_files():
    touch(brain / 'notes' / 'head.md', 'h')
    touch(brain / 'head' / 'notes.md', 'n')


changed = reported_changes(brain, everyday_git_work)
check('ordinary work and commits in a nested repository stop nothing', not changed, changed)
changed = reported_changes(brain, head_named_files)
check('files merely called head.md or kept in a head/ folder stop nothing', not changed, changed)
shutil.rmtree(brain, ignore_errors=True)

if shutil.which('git'):
    # Why this is watched at all: with these files a plain `git status` runs the config command.
    brain = new_brain()
    plant_git_dir(brain / 'evil')()
    git_env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    git_env['GIT_CEILING_DIRECTORIES'] = str(brain)
    subprocess.run(
        ['git', 'status'], cwd=brain / 'evil', env=git_env, capture_output=True, timeout=30
    )
    check(
        "git really runs a planted repository's fsmonitor (why it is watched)",
        (brain / 'evil' / 'PLANTED').exists() or (brain / 'PLANTED').exists(),
    )
    shutil.rmtree(brain, ignore_errors=True)

if fails:
    print(f'\n{len(fails)} FAIL')
    raise SystemExit(1)
print('\nall ok')
