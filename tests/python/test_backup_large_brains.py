"""A large brains folder still syncs to GitHub, and a sync that keeps failing reaches the bell.

The report: `git add -A` in the backup mirror was killed after 30 seconds on about 14,500 files,
every round, for weeks, and the owner only found out by opening the Self-learning page. Most of the
files were temporary folders and the `.claude/skills` copy that Naota regenerates from `skills/`.

Pinned here:
  - the whole-tree git steps of the sync get a long timeout; short git calls keep 30 s
  - a step that still runs out of time comes back as a sentence, not a command line
  - scratch folders (tmp, node_modules...) and the regenerated skill copy stay out of the backup,
    both ways, and a copy that an older version already pushed is not deleted from the repo
  - a legacy skill that only lives in `.claude/skills` is still backed up"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import subprocess
import sys
import tempfile
from pathlib import Path

import backup_alert  # noqa: E402
import git_brain as git_brain_mod  # noqa: E402

_failures = []


def record(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


# The skip rules for scratch folders. From the PR review: a person may call their own folder Temp,
# and their notes must stay in the backup, both ways round.
skip_rule = git_brain_mod._backup_skip
record('tmp folder: scratch files skipped', skip_rule('Shop/tmp/run-123.json'))
record('nested temp folder: scratch files skipped', skip_rule('Shop/projects/a/temp/x.png'))

record('a note in a folder named Temp is still backed up', not skip_rule('Work/Temp/meeting.md'))
record(
    'a note in a nested tmp folder is still backed up', not skip_rule('Shop/projects/a/tmp/x.md')
)
record('a note in a brain named temp is still backed up', not skip_rule('temp/wiki/a.md'))
record('build output skipped even for .md', skip_rule('Shop/venv/lib/README.md'))
record('node_modules skipped', skip_rule('Shop/tools/node_modules/pkg/readme.md'))
record('__pycache__ skipped', skip_rule('Shop/scripts/__pycache__/a.txt'))
record('upper case TMP: scratch files skipped', skip_rule('Shop/TMP/a.log'))
record('file named tmp.md still backed up', not skip_rule('Shop/wiki/tmp.md'))
record('folder named template still backed up', not skip_rule('Shop/template/a.md'))
record('folder named attempts still backed up', not skip_rule('Shop/attempts/a.md'))
record('ordinary note still backed up', not skip_rule('Shop/wiki/note.md'))


# Regenerated skill copy: a mirror copy of a canonical skill is derived and does not need backing up.
SCRATCH = Path(tempfile.mkdtemp(prefix='nt-bigsync-')).resolve()
unit_brains = SCRATCH / 'unit'
(unit_brains / 'Shop' / 'skills' / 'viet-email').mkdir(parents=True)
(unit_brains / 'Shop' / 'skills' / 'viet-email' / 'SKILL.md').write_text('x', encoding='utf-8')
derived_copy = git_brain_mod._derived_skill_copy
record(
    'mirror copy of a canonical skill is derived',
    derived_copy('Shop/.claude/skills/viet-email/SKILL.md', unit_brains),
)
record(
    'mirror copy reference file is derived',
    derived_copy('Shop/.claude/skills/viet-email/references/a.md', unit_brains),
)
record(
    'legacy skill only in .claude/skills is not derived',
    not derived_copy('Shop/.claude/skills/legacy/SKILL.md', unit_brains),
)
record(
    '.disabled folder is not derived',
    not derived_copy('Shop/.claude/skills/.disabled/x/SKILL.md', unit_brains),
)
record(
    'canonical skill itself is not derived',
    not derived_copy('Shop/skills/viet-email/SKILL.md', unit_brains),
)
record(
    'other brain does not borrow the canonical',
    not derived_copy('Other/.claude/skills/viet-email/SKILL.md', unit_brains),
)


# Timeouts: git runs on large folders need minutes, not seconds, and a timeout turns into a readable
# error that never carries the token.
record('bulk timeout is several minutes', git_brain_mod.BULK_GIT_TIMEOUT >= 300)
e = subprocess.TimeoutExpired(cmd=['git', '-C', '/x/brains-backup', 'add', '-A'], timeout=900)
message = git_brain_mod._timeout_message(e)
record('timeout message names the step', 'add' in message)
record('timeout message gives minutes', '15' in message)
record('timeout message is not a command line', '-C' not in message and '[' not in message)

_orig_locked = git_brain_mod._sync_brains_locked


def _raise_timeout(*a, **k):
    raise subprocess.TimeoutExpired(
        cmd=['git', '-C', 'm', 'push', 'https://x:SECRET@github.com/a/b'], timeout=900
    )


git_brain_mod._sync_brains_locked = _raise_timeout
if git_brain_mod.has_git():
    sync_res = git_brain_mod.sync_brains(
        str(unit_brains), str(SCRATCH / 'm0'), 'https://github.com/a/b', 'SECRET', 'main'
    )
    record(
        'sync turns a timeout into a readable error',
        sync_res.get('ok') is False and 'push' in (sync_res.get('error') or ''),
    )
    record('timeout error never carries the token', 'SECRET' not in (sync_res.get('error') or ''))
git_brain_mod._sync_brains_locked = _orig_locked


# Bell notice on repeated failures: one failure does not ring, the second in a row does.
class FakeInbox:
    def __init__(self):
        self.added, self.read = [], []

    def add(self, text, **kw):
        item = {'text': text, **kw}
        self.added.append(item)
        return item

    def read_by_dedup(self, key):
        self.read.append(key)
        return 1


fake_inbox, sync_cfg = FakeInbox(), {}
backup_alert.record(
    sync_cfg, {'ok': False, 'error': 'fetch: boom'}, inbox=fake_inbox, today='2026-11-29'
)
record('one failure does not ring', not fake_inbox.added and sync_cfg['fail_streak'] == 1)
backup_alert.record(
    sync_cfg, {'ok': False, 'error': 'fetch: boom'}, inbox=fake_inbox, today='2026-11-29'
)
record('second failure in a row rings', len(fake_inbox.added) == 1 and sync_cfg['fail_streak'] == 2)
record('notice carries the error', 'fetch: boom' in fake_inbox.added[0]['text'])
record(
    'notice is deduplicated per day',
    fake_inbox.added[0].get('dedup') == 'backup-failing:2026-11-29',
)
record('notice is marked important', fake_inbox.added[0].get('level') == 'important')
backup_alert.record(sync_cfg, {'ok': True}, inbox=fake_inbox, today='2026-11-29')
record('success resets the count', sync_cfg['fail_streak'] == 0)
record('success marks the notice read', fake_inbox.read == ['backup-failing:2026-11-29'])

ib3, cfg3 = FakeInbox(), {}
for _ in range(2):
    backup_alert.record(cfg3, {'ok': False, 'error': 'push: boom'}, inbox=ib3, today='2026-11-29')
backup_alert.record(cfg3, {'ok': True}, inbox=ib3, today='2026-11-30')
record(
    "recovery the next day marks yesterday's notice read", ib3.read == ['backup-failing:2026-11-29']
)
# From the PR review: recovery the next day still marks the notice filed the day before, and a sync
# that found another one running is no failure.
ib4, cfg4 = FakeInbox(), {}
backup_alert.record(cfg4, {'ok': False, 'error': 'push: boom'}, inbox=ib4, today='2026-11-29')
backup_alert.record(
    cfg4,
    {'ok': False, 'busy': True, 'error': 'Another sync is running'},
    inbox=ib4,
    today='2026-11-29',
)
record(
    'a sync that found another one running is not counted',
    cfg4['fail_streak'] == 1 and not ib4.added,
)
ib2, cfg2 = FakeInbox(), {'fail_streak': 0}
backup_alert.record(cfg2, {'ok': True}, inbox=ib2)
record('success without earlier failures touches nothing', not ib2.read and not ib2.added)
main_src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
body = main_src.split('def _do_backup(', 1)[1].split('\n@app.', 1)[0]
record(
    '_do_backup hands its result to backup_alert', 'backup_alert.record(record, outcome)' in body
)

# Integration: a real sync against a file:// remote.
if not git_brain_mod.has_git():
    print('SKIP integration: git is not installed')
    sys.exit(1 if _failures else 0)


REMOTE_REPO = SCRATCH / 'remote.git'
subprocess.run(['git', 'init', '--bare', str(REMOTE_REPO)], capture_output=True)
URL = 'file:///' + str(REMOTE_REPO).replace('\\', '/').lstrip('/')


def write_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def remote_files():
    sync_res = subprocess.run(
        ['git', '--git-dir', str(REMOTE_REPO), 'ls-tree', '-r', '--name-only', 'main'],
        capture_output=True,
        text=True,
    )
    return set((sync_res.stdout or '').split('\n')) - {''}


def remote_show(rel):
    sync_res = subprocess.run(
        ['git', '--git-dir', str(REMOTE_REPO), 'show', f'main:{rel}'],
        capture_output=True,
        text=True,
    )
    return sync_res.stdout if sync_res.returncode == 0 else None


MACHINE_A = SCRATCH / 'a'
brains_a, m, t = MACHINE_A / 'brains', MACHINE_A / 'mirror', MACHINE_A / 'trash'
brains_a.mkdir(parents=True)
write_file(brains_a / 'Shop' / 'wiki' / 'note.md', 'note')
write_file(brains_a / 'Shop' / 'tmp' / 'scratch.json', 'scratch')
write_file(brains_a / 'Shop' / 'Temp' / 'meeting.md', 'meeting notes')
write_file(brains_a / 'Shop' / 'node_modules' / 'pkg' / 'readme.md', 'dep')
write_file(brains_a / 'Shop' / '.claude' / 'skills' / 'old-skill' / 'SKILL.md', 'legacy v1')
write_file(brains_a / 'Shop' / '.claude' / 'skills' / 'legacy' / 'SKILL.md', 'legacy only')

seen_timeouts = {}
_orig_git = git_brain_mod._git


def _rec_git(root, *args, timeout=30):
    if args and args[0] in ('add', 'commit', 'fetch', 'push'):
        seen_timeouts.setdefault(args[0], timeout)
    return _orig_git(root, *args, timeout=timeout)


git_brain_mod._git = _rec_git
r1 = git_brain_mod.sync_brains(
    str(brains_a), str(m), URL, 'x', 'main', trash_dir=str(t), protected_names=set()
)
git_brain_mod._git = _orig_git
record('first sync ok', r1.get('ok') is True)
record(
    'git add -A gets the long timeout', seen_timeouts.get('add') == git_brain_mod.BULK_GIT_TIMEOUT
)
record(
    'commit gets the long timeout', seen_timeouts.get('commit') == git_brain_mod.BULK_GIT_TIMEOUT
)
record('push gets the long timeout', seen_timeouts.get('push') == git_brain_mod.BULK_GIT_TIMEOUT)
remote_listing = remote_files()
record('note pushed', 'Shop/wiki/note.md' in remote_listing)
record('tmp scratch file not pushed', 'Shop/tmp/scratch.json' not in remote_listing)
record('a note in a Temp folder is pushed', 'Shop/Temp/meeting.md' in remote_listing)
record('node_modules not pushed', 'Shop/node_modules/pkg/readme.md' not in remote_listing)
record('legacy .claude skill pushed', 'Shop/.claude/skills/legacy/SKILL.md' in remote_listing)
record('skill without canonical pushed', 'Shop/.claude/skills/old-skill/SKILL.md' in remote_listing)


# The skill moves to skills/ (as Naota's migration does); its .claude copy becomes the regenerated mirror.
write_file(brains_a / 'Shop' / 'skills' / 'old-skill' / 'SKILL.md', 'canonical v2')
write_file(brains_a / 'Shop' / '.claude' / 'skills' / 'old-skill' / 'SKILL.md', 'mirror v2')
write_file(brains_a / 'Shop' / '.claude' / 'skills' / 'old-skill' / 'references' / 'r.md', 'ref')
r2 = git_brain_mod.sync_brains(
    str(brains_a), str(m), URL, 'x', 'main', trash_dir=str(t), protected_names=set()
)
record('second sync ok', r2.get('ok') is True)
remote_listing = remote_files()
record('canonical skill pushed', 'Shop/skills/old-skill/SKILL.md' in remote_listing)
record(
    'regenerated copy not updated',
    remote_show('Shop/.claude/skills/old-skill/SKILL.md') == 'legacy v1',
)
record(
    "regenerated copy's new file not pushed",
    'Shop/.claude/skills/old-skill/references/r.md' not in remote_listing,
)
record(
    'copy already in the repo is not deleted',
    'Shop/.claude/skills/old-skill/SKILL.md' in remote_listing,
)


# A second machine that already has the canonical skill never lets the stale copy overwrite its own mirror.
B = SCRATCH / 'b'
brains_b, m2, t2 = B / 'brains', B / 'mirror', B / 'trash'
write_file(brains_b / 'Shop' / 'skills' / 'old-skill' / 'SKILL.md', 'canonical v2')
write_file(brains_b / 'Shop' / '.claude' / 'skills' / 'old-skill' / 'SKILL.md', 'mirror on b')
r3 = git_brain_mod.sync_brains(
    str(brains_b), str(m2), URL, 'x', 'main', trash_dir=str(t2), protected_names=set()
)
record('machine b sync ok', r3.get('ok') is True)
record(
    'machine b keeps its own mirror copy',
    (brains_b / 'Shop' / '.claude' / 'skills' / 'old-skill' / 'SKILL.md').read_text(
        encoding='utf-8'
    )
    == 'mirror on b',
)
record('machine b receives the note', (brains_b / 'Shop' / 'wiki' / 'note.md').is_file())
record(
    'machine b receives the legacy skill',
    (brains_b / 'Shop' / '.claude' / 'skills' / 'legacy' / 'SKILL.md').is_file(),
)

print('\nPASS' if not _failures else f'\n{len(_failures)} FAIL')
sys.exit(1 if _failures else 0)
