"""Agent run logs and text under attachments never reach the GitHub backup.

The brain .gitignore ignores both, but it is only written when learning is on, so a brain without
it pushed `memory/agents/<slug>/runs/*.md` and the text Naota extracts from Team attachments. The
backup filter now keeps them out by itself, and treats copies that an older version already pushed
as out of scope (not overwritten, not deleted, not applied back), so a machine still on an older
version never loses its local copies.

Run: python tests/python/test_backup_raw_kept_out.py (needs git, uses a local file:// remote, no
network)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import subprocess
import sys
import tempfile
from pathlib import Path

import git_brain as git_brain_mod  # noqa: E402

_failures = []


def record(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


# The filter itself: run logs and attachment text are skipped, while agent MEMORY.md, other agent
# files, a folder merely called `runs`, and a file merely named attachments.md stay in the backup.
skip_rule = git_brain_mod._backup_skip
record('run log skipped', skip_rule('b/memory/agents/viet-email/runs/2026-10-18.md'))
record('run log skipped (capital Memory)', skip_rule('b/Memory/agents/x/runs/2026-10-18.md'))
record('run log skipped (nested under runs)', skip_rule('b/memory/agents/x/runs/sub/a.json'))
record('agent MEMORY.md still backed up', not skip_rule('b/memory/agents/x/MEMORY.md'))
record('other agent file still backed up', not skip_rule('b/memory/agents/x/notes.md'))
record('a folder named runs elsewhere still backed up', not skip_rule('b/projects/runs/plan.md'))
record('team attachment text skipped', skip_rule('b/attachments/teams/T1/hop-dong.txt'))
record('numbered Attachments text skipped', skip_rule('b/05 - Attachments/bang-gia.csv'))
record(
    'attachment image still follows sync_images (on)',
    not skip_rule('b/attachments/sp.jpg', sync_images=True),
)
record('attachment image still follows sync_images (off)', skip_rule('b/attachments/sp.jpg'))
record('ordinary note still backed up', not skip_rule('b/wiki/note.md'))
record('file merely named attachments.md still backed up', not skip_rule('b/wiki/attachments.md'))

if not git_brain_mod.has_git():
    print('SKIP integration: git is not installed')
    sys.exit(1 if _failures else 0)

SCRATCH = Path(tempfile.mkdtemp(prefix='nt-rawout-')).resolve()
REMOTE_REPO = SCRATCH / 'remote.git'
subprocess.run(['git', 'init', '--bare', str(REMOTE_REPO)], capture_output=True)
URL = 'file:///' + str(REMOTE_REPO).replace('\\', '/').lstrip('/')


def machine(tag):
    brains_dir, m, t = SCRATCH / tag / 'brains', SCRATCH / tag / 'mirror', SCRATCH / tag / 'trash'
    brains_dir.mkdir(parents=True, exist_ok=True)
    return str(brains_dir), str(m), str(t)


def write_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def run_sync(brains_dir, m, t):
    return git_brain_mod.sync_brains(
        brains_dir, m, URL, 'x', 'main', trash_dir=t, protected_names=set()
    )


def remote_files():
    sync_res = subprocess.run(
        ['git', '--git-dir', str(REMOTE_REPO), 'ls-tree', '-r', '--name-only', 'main'],
        capture_output=True,
        text=True,
    )
    return set((sync_res.stdout or '').split())


def remote_show(rel):
    sync_res = subprocess.run(
        ['git', '--git-dir', str(REMOTE_REPO), 'show', f'main:{rel}'],
        capture_output=True,
        text=True,
    )
    return sync_res.stdout if sync_res.returncode == 0 else None


RUN_LOG = 'Shop/memory/agents/viet-email/runs/2026-10-18.md'
ATTACH_TXT = 'Shop/attachments/teams/T1/hop-dong.txt'


# A brain WITHOUT .gitignore (learning off): only knowledge goes up.
a_brains, a_mirror, a_trash = machine('A')
write_file(Path(a_brains) / 'Shop/wiki/note.md', 'knowledge')
write_file(Path(a_brains) / 'Shop/memory/agents/viet-email/MEMORY.md', 'lessons')
write_file(Path(a_brains) / RUN_LOG, 'raw run log with a customer phone number')
write_file(Path(a_brains) / ATTACH_TXT, 'text extracted from a contract')
record(
    'brain has no .gitignore (the case in the report)',
    not (Path(a_brains) / 'Shop/.gitignore').exists(),
)
sync_res = run_sync(a_brains, a_mirror, a_trash)
remote_names = remote_files()
record('A: sync ok', sync_res.get('ok') and sync_res.get('pushed'))
record('A: note pushed', 'Shop/wiki/note.md' in remote_names)
record('A: agent MEMORY.md pushed', 'Shop/memory/agents/viet-email/MEMORY.md' in remote_names)
record('A: run log NOT pushed', RUN_LOG not in remote_names)
record('A: attachment text NOT pushed', ATTACH_TXT not in remote_names)
record(
    'A: local raw files untouched',
    (Path(a_brains) / RUN_LOG).exists() and (Path(a_brains) / ATTACH_TXT).exists(),
)


# An older version (no filter) already pushed raw files to the repo.
old_brains, Om, Ot = machine('Old')
write_file(Path(old_brains) / RUN_LOG, 'old machine run log')
_orig = git_brain_mod._raw_kept_out
git_brain_mod._raw_kept_out = lambda rel: False
try:
    sync_res = run_sync(old_brains, Om, Ot)
finally:
    git_brain_mod._raw_kept_out = _orig
record(
    'old version: raw run log reached the remote', sync_res.get('ok') and RUN_LOG in remote_files()
)


# The updated machine A syncs again with its own, different run log. It must neither delete the old
# machine's raw file from the repo nor overwrite it, and its own local copy is not replaced either.
write_file(Path(a_brains) / RUN_LOG, 'raw run log, appended')
write_file(Path(a_brains) / 'Shop/wiki/note2.md', 'more knowledge')
sync_res = run_sync(a_brains, a_mirror, a_trash)
remote_names = remote_files()
record('A again: sync ok', sync_res.get('ok') and sync_res.get('pushed'))
record('A again: new note pushed', 'Shop/wiki/note2.md' in remote_names)
record("A again: does NOT delete the old version's run log from the repo", RUN_LOG in remote_names)
record(
    'A again: does NOT overwrite it with its own run log',
    remote_show(RUN_LOG) == 'old machine run log',
)
record(
    'A again: its own local run log is not replaced by the repo copy',
    (Path(a_brains) / RUN_LOG).read_text(encoding='utf-8') == 'raw run log, appended',
)


# The older machine syncs again: nothing it pushed was deleted, so its local copy survives.
sync_res = run_sync(old_brains, Om, Ot)
record(
    'old version: local run log still there',
    sync_res.get('ok') and (Path(old_brains) / RUN_LOG).exists(),
)


# A fresh updated machine restoring from the repo does not pull the raw files back.
new_brains, Nm, Nt = machine('New')
sync_res = run_sync(new_brains, Nm, Nt)
record(
    'new machine: knowledge restored',
    sync_res.get('ok') and (Path(new_brains) / 'Shop/wiki/note.md').exists(),
)
record('new machine: raw run log not restored', not (Path(new_brains) / RUN_LOG).exists())


# Deleting a brain on purpose also clears the raw leftovers in the mirror. An older version copied the
# run log into the mirror; the brain's .gitignore kept it untracked there and the updated version
# never prunes it, so only the tombstone step can clean it up.
write_file(Path(a_brains) / 'Gone/wiki/a.md', 'x')
write_file(Path(a_brains) / 'Gone/memory/agents/x/runs/2026-10-18.md', 'raw')
git_brain_mod._ensure_gitignore_lines(str(Path(a_brains) / 'Gone'))
git_brain_mod._raw_kept_out = lambda rel: False
try:
    run_sync(a_brains, a_mirror, a_trash)
finally:
    git_brain_mod._raw_kept_out = _orig
run_sync(a_brains, a_mirror, a_trash)
record(
    'Gone: untracked raw leftover sits in the mirror',
    (Path(a_mirror) / 'Gone/memory/agents/x/runs/2026-10-18.md').exists()
    and 'Gone/memory/agents/x/runs/2026-10-18.md' not in remote_files(),
)
git_brain_mod.move_to_trash(str(Path(a_brains) / 'Gone'), a_trash, 'Gone')
git_brain_mod.write_tombstone(a_brains, 'Gone')
sync_res = run_sync(a_brains, a_mirror, a_trash)
record('Gone: sync ok', sync_res.get('ok'))
record(
    'Gone: mirror folder removed, so it cannot come back after the tombstone expires',
    not (Path(a_mirror) / 'Gone').exists(),
)

print()
print('ALL PASS' if not _failures else f'{len(_failures)} FAIL: {_failures}')
sys.exit(1 if _failures else 0)
