"""Brain backup on the signed-in GitHub account (backup_github.py, owner 20/11/2026).

    python tests/run.py backup_github_link   (no network: a local fake GitHub, bare repos as remotes; needs git)

The owner: once GitHub is connected, linking the two-way brain sync must be easy too, with no URL or
token to paste. Covered here:
  1. The sync token: a pasted backup token still wins; a backup linked through GitHub uses the
     connection's token; a backup with a URL but no token of its own borrows the connection.
  2. The picker lists only PRIVATE repos that the account can push to.
  3. Linking refuses a public repo; on success it saves GitHub's clone URL and the default branch
     and turns auto on.
  4. "Create" makes a private repo and links it; a name already taken links the existing repo; a
     token that may not create repos (a "Sign in with GitHub" token) gets github.com/new filled in
     plus the page for giving Naota access.
  5. A sync really runs on the linked config (empty repo first, then a second machine pulls the
     brain back).
  6. Unlink forgets the repo and stops auto sync, and leaves a pasted token alone."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

_STATE_DIR = tempfile.mkdtemp(prefix='naota-bkgh-')
os.environ['NAOTA_STATE_DIR'] = _STATE_DIR

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN, git  # noqa: E402

gh_stub = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = gh_stub.url

import backup_github  # noqa: E402
import config  # noqa: E402
import git_brain  # noqa: E402
import github_repos  # noqa: E402

_failures = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


def expect_raises(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except backup_github.BackupLinkError as e:
        return str(e)
    return ''


def read_backup():
    return dict(config.read_settings().get('backup') or {})


def write_backup(**kw):
    config.update_settings({'backup': kw})


gh_stub.add_repo('tester/notes-private', private=True)
gh_stub.add_repo('tester/site-public', private=False)
gh_stub.add_repo('tester/read-only', private=True, push=False)


record(
    # Part 1: which token the sync uses. A pasted backup token wins; a backup linked through GitHub uses
    # the connection's token; a URL without a token of its own borrows the connection.
    'nothing configured: no token, not ready',
    backup_github.effective_token(read_backup()) == ''
    and not backup_github.ready(read_backup())
    and backup_github.token_source(read_backup()) == '',
)
write_backup(repo_url='https://github.com/tester/x', token='github_pat_pasted')
record(
    'pasted token without GitHub: used as is',
    backup_github.effective_token(read_backup()) == 'github_pat_pasted'
    and backup_github.token_source(read_backup()) == 'token',
)
github_repos.connect(GOOD_TOKEN)
record(
    'pasted token still wins over the connection',
    backup_github.effective_token(read_backup()) == 'github_pat_pasted',
)
write_backup(use_github=True)
record(
    "linked through GitHub: the connection's token",
    backup_github.effective_token(read_backup()) == GOOD_TOKEN
    and backup_github.token_source(read_backup()) == 'github',
)
write_backup(token='', use_github=False)
record(
    'URL and no token of its own: borrows the connection',
    backup_github.effective_token(read_backup()) == GOOD_TOKEN
    and backup_github.ready(read_backup()),
)
github_repos.disconnect()
record('connection gone and no own token: not ready', not backup_github.ready(read_backup()))
github_repos.connect(GOOD_TOKEN)


# Part 2: the picker lists only private repos the account can push to.
repo_names = [r['full_name'] for r in backup_github.repos()]
record('picker lists the private repo', 'tester/notes-private' in repo_names)
record('picker hides public repos', 'tester/site-public' not in repo_names)
record('picker hides repos the account cannot push to', 'tester/read-only' not in repo_names)


# Part 3: linking refuses a public repo; on success it stores GitHub's clone URL and default branch.
record(
    'linking a public repo is refused',
    'public' in expect_raises(backup_github.link, 'tester/site-public').lower()
    or 'công khai' in expect_raises(backup_github.link, 'tester/site-public'),
)
record('linking a bad name is refused', bool(expect_raises(backup_github.link, 'nope')))
record(
    'linking an unknown repo is refused', bool(expect_raises(backup_github.link, 'tester/ghost'))
)
write_backup(enabled=False, token='github_pat_old')
linked = backup_github.link('tester/notes-private')
cfg = read_backup()
record(
    "link saves GitHub's clone URL",
    cfg['repo_url'] == gh_stub.repos['tester/notes-private']['clone_url']
    and linked['full_name'] == 'tester/notes-private',
)
record(
    'link rides on the connection and turns auto sync on',
    cfg['use_github'] is True and cfg['enabled'] is True,
)
record("link uses the repo's default branch", cfg['branch'] == 'main')
record(
    "after linking, the connection's token wins over the old pasted one",
    backup_github.effective_token(cfg) == GOOD_TOKEN,
)


# Part 4: create makes a private repo and links it; a name already taken links the existing repo.
linked = backup_github.create('')
record(
    'create makes a private repo with the default name',
    linked.get('created') is True
    and gh_stub.repos.get('tester/' + backup_github.DEFAULT_NAME, {}).get('private') is True,
)
record(
    'create links the new repo',
    read_backup()['repo_url'] == gh_stub.repos['tester/' + backup_github.DEFAULT_NAME]['clone_url'],
)
linked = backup_github.create(backup_github.DEFAULT_NAME)
record('create on a taken name links the existing repo', linked.get('existing') is True)
record('create refuses an odd name', bool(expect_raises(backup_github.create, 'bad name/../x')))
gh_stub.can_create = False
linked = backup_github.create('brain-two')
record(
    'token that may not create repos: manual steps, nothing linked',
    linked.get('manual') is True
    and 'name=brain-two' in linked['new_url']
    and 'visibility=private' in linked['new_url']
    and read_backup()['repo_url']
    == gh_stub.repos['tester/' + backup_github.DEFAULT_NAME]['clone_url'],
)
record("pasted token: no 'give Naota access' page", linked['install_url'] == '')
gh_stub.can_create = True


# Part 5: a real sync on the linked config.
if git_brain.has_git():
    brains_a = Path(tempfile.mkdtemp(prefix='brains-a-'))
    (brains_a / 'brain' / 'notes').mkdir(parents=True)
    (brains_a / 'brain' / 'notes' / 'hello.md').write_text(
        '# Hello from machine A\n', encoding='utf-8'
    )
    cfg = read_backup()
    sync_res = git_brain.sync_brains(
        str(brains_a),
        str(Path(_STATE_DIR) / 'mirror-a'),
        cfg['repo_url'],
        backup_github.effective_token(cfg),
        cfg['branch'],
    )
    record(
        'first sync pushes the brain to the linked empty repo',
        sync_res.get('ok') is True and sync_res.get('pushed'),
    )
    brains_b = Path(tempfile.mkdtemp(prefix='brains-b-'))
    sync_res = git_brain.sync_brains(
        str(brains_b),
        str(Path(_STATE_DIR) / 'mirror-b'),
        cfg['repo_url'],
        backup_github.effective_token(cfg),
        cfg['branch'],
    )
    pulled = brains_b / 'brain' / 'notes' / 'hello.md'
    record(
        'a second machine linked to the same repo gets the brain back',
        sync_res.get('ok') is True
        and pulled.is_file()
        and 'machine A' in pulled.read_text(encoding='utf-8'),
    )
else:
    print('skip  sync (git missing)')


# Part 6: unlink forgets the repo and stops auto sync, keeps a pasted token, and never touches GitHub.
backup_github.unlink()
cfg = read_backup()
record(
    'unlink forgets the repo and stops auto sync',
    cfg['repo_url'] == '' and cfg['enabled'] is False and cfg['use_github'] is False,
)
record('unlink keeps a pasted token', cfg['token'] == 'github_pat_old')
record('unlink never touches GitHub', 'tester/' + backup_github.DEFAULT_NAME in gh_stub.repos)


# The "Sign in with GitHub" case, where a few steps stay manual.
config.update_settings({'github': {'source': 'app', 'token': GOOD_TOKEN, 'login': 'tester'}})
gh_stub.can_create = False
linked = backup_github.create('brain-three')
record(
    'app sign-in: manual steps include the page to give Naota access',
    linked.get('manual') is True and '/installations/new' in (linked.get('install_url') or ''),
)

gh_stub.close()
if _failures:
    print(f'\n{len(_failures)} FAILED')
    sys.exit(1)
print('\nall ok')
