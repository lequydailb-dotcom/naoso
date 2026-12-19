"""GitHub in chat, phase G1: built-in connection, one clone per brain, repos attached to chats, guards on removal.

    python tests/run.py github_repos      (offline: a local fake GitHub with bare repos as remotes; git required)

From github-trong-chat-spec, these acceptance criteria are pinned here:
  1. Choosing a repo again reuses its clone; there is never a second clone.
  2. Two chats on one repo get two separate worktrees, so neither overwrites the files of the other.
  3. Removing a repo from the brain is refused while commits are unpushed, and GitHub is never asked to delete.
  4. A folder the user added by hand is never deleted from disk when it leaves the registry.
Also: the token is stored encrypted and never shows in git's argv or the remote URL of the clone;
clones live outside the brain tree; a pinned folder and attached repos work side by side.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-gh-')
os.environ['NAOTA_STATE_DIR'] = STATE

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN, git  # noqa: E402

fake = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake.url

import config  # noqa: E402
import coding_store  # noqa: E402
import github_repos  # noqa: E402

failures = []
APP, LIB, DOCS = 'acme/app', 'acme/lib', 'acme/docs'


def check(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


def raises(fn, *a, **kw):
    """The RepoError message from fn, or '' when it does not raise."""
    try:
        fn(*a, **kw)
    except github_repos.RepoError as exc:
        return str(exc)
    return ''


def names(repos):
    return [entry['full_name'] for entry in repos]


def on_chat(sid):
    return names(github_repos.session_repos(sid, BRAIN))


def app_lookups():
    return len([c for c in fake.calls if c[1] == '/repos/acme/app'])


def main_py(tree):
    return (tree / 'src' / 'main.py').read_text()


BRAIN = tempfile.mkdtemp(prefix='brain-')
fake.add_repo(APP, files={'README.md': 'app\n', 'src/main.py': "print('hi')\n"})
fake.add_repo(LIB, default_branch='trunk')

# === 1. The connection ===
check('nothing is connected at the start', github_repos.status()['connected'] is False)
check(
    'a bad token is refused with a plain reason', 'GitHub' in raises(github_repos.connect, 'nope')
)
status = github_repos.connect(GOOD_TOKEN)
check(
    'a good token connects and shows the login', status['connected'] and status['login'] == 'tester'
)
stored = json.loads(config.SETTINGS_PATH.read_text(encoding='utf-8'))
check('the token is not stored in plain text', GOOD_TOKEN not in json.dumps(stored))
check('status never includes the token', GOOD_TOKEN not in json.dumps(github_repos.status()))
fake.scopes = 'public_repo'
github_repos.disconnect()
status = github_repos.connect(GOOD_TOKEN)
check(
    'a classic token without some scopes names them', set(status['missing']) == {'repo', 'workflow'}
)
for token, classic, label in (
    ('github_pat_x', False, 'a fine-grained token is never scope-checked'),
    ('ghu_x', False, 'a GitHub App user token is never scope-checked'),
    ('ghp_x', True, 'a classic personal token is scope-checked'),
):
    check(label, github_repos._is_classic(token) is classic)
fake.scopes = 'repo, workflow'
github_repos.connect(GOOD_TOKEN)

# Reusing the token of the brain backup.
github_repos.disconnect()
config.update_settings({'backup': {'token': GOOD_TOKEN}})
check('status offers the backup token', github_repos.status()['backup_token'] is True)
status = github_repos.connect_backup()
check(
    'after a check the backup token can be reused',
    status['connected'] and status['source'] == 'backup',
)
check('the token in use is the backup one', github_repos.token() == GOOD_TOKEN)

# === 2. Listing remote repos ===
listed = github_repos.remote_repos('', BRAIN)
check('the repos of the account are listed', {x['full_name'] for x in listed} == {APP, LIB})
check('a search narrows the list', names(github_repos.remote_repos('lib', BRAIN)) == [LIB])

# === 3. Clone and attach ===
first = github_repos.attach('chat-one', BRAIN, BRAIN, [APP])['repos']
check('attach returns the repo', len(first) == 1 and first[0]['full_name'] == APP)
clone = Path(first[0]['clone'])
check(
    'the clone sits under STATE_DIR/repos, outside the brain',
    str(clone).startswith(str(Path(STATE) / 'repos')) and not str(clone).startswith(BRAIN),
)
origin = git(['remote', 'get-url', 'origin'], clone).stdout.strip()
check('origin contains no token', GOOD_TOKEN not in origin and 'x-access-token' not in origin)
check(
    'the git config of the clone holds no token',
    GOOD_TOKEN not in (clone / '.git' / 'config').read_text(),
)
tree_one = Path(first[0]['worktree'])
check('this chat has a worktree of its own', tree_one.is_dir() and tree_one != clone)
check('it is on branch naota/<chat>', first[0]['branch'] == 'naota/chatone')
check(
    'the engine works inside the worktree', coding_store.cwd_cua_phien('chat-one') == str(tree_one)
)

second = github_repos.attach('chat-two', BRAIN, BRAIN, [APP])['repos']
check('criterion 1: picking it again reuses the clone', Path(second[0]['clone']) == clone)
check('the brain holds a single clone of the repo', len(github_repos.list_local(BRAIN)) == 1)
tree_two = Path(second[0]['worktree'])
check(
    'criterion 2: the second chat gets another worktree', tree_two.is_dir() and tree_two != tree_one
)
(tree_one / 'src' / 'main.py').write_text("print('one')\n", encoding='utf-8')
(tree_two / 'src' / 'main.py').write_text("print('two')\n", encoding='utf-8')
check(
    'criterion 2: what one chat edits leaves the other alone',
    main_py(tree_one) == "print('one')\n" and main_py(tree_two) == "print('two')\n",
)
check('the shared clone is left as it was', main_py(clone) == "print('hi')\n")

# The prompt block names the worktree and forbids pushing.
block = github_repos.prompt_block('chat-one', BRAIN)
check('the prompt block names the worktree', str(tree_one) in block and APP in block)
check('the prompt block tells the model not to push', 'git push' in block)

# A pinned folder and attached repos side by side.
pinned = tempfile.mkdtemp(prefix='pinned-')
record = coding_store.them_thu_muc(pinned, brain=BRAIN)
folder_ids = [record['id']] + [r['id'] for r in coding_store.thu_muc_cua_phien('chat-one')]
coding_store.dat_rang_buoc('chat-one', thu_muc_ids=folder_ids)
check(
    'the pinned folder stays the main one',
    coding_store.cwd_cua_phien('chat-one') == str(Path(pinned).resolve()),
)
work_dirs = [r['lam_viec'] for r in coding_store.thu_muc_cua_phien('chat-one')]
check(
    'the repo is reached through its worktree, not through the clone',
    str(tree_one) in work_dirs and str(clone) not in work_dirs,
)
coding_store.dat_rang_buoc('chat-one', thu_muc_ids=folder_ids[1:])

# Two repos in one chat, the second with another default branch.
both = github_repos.attach('chat-one', BRAIN, BRAIN, [APP, LIB])['repos']
check('a chat can hold two repos', names(both) == [APP, LIB])
lib = next(r for r in both if r['full_name'] == LIB)
ancestor = git(
    ['merge-base', '--is-ancestor', 'origin/trunk', 'HEAD'], lib['worktree'], check=False
)
check('the second repo branches off its own default branch', ancestor.returncode == 0)

# === 4. Guards on detach and removal ===
check(
    'detach is refused while the worktree of this chat has unsaved edits',
    APP in raises(github_repos.detach, 'chat-one', APP, BRAIN),
)

# From a user report (the chat kept flipping back to the old repo): the picker sent the WHOLE list of
# the chat on every tick, and one repo that could not be removed refused the lot, so the repo just
# ticked was lost too. Adding and removing are now separate (`add`, `detach`), and the refusal has a
# code the picker can respond to.
fake.add_repo(DOCS)
try:
    github_repos.detach('chat-one', APP, BRAIN)
    refusal = None
except github_repos.RepoError as exc:
    refusal = exc
check(
    "the refusal has a code and states what is at risk, so the picker can ask 'remove anyway?'",
    refusal is not None
    and refusal.code == 'work_at_risk'
    and refusal.data == {'full_name': APP, 'risk': 'dirty', 'count': 0},
)
whole_list = raises(github_repos.attach, 'chat-one', BRAIN, BRAIN, [LIB, DOCS])
check(
    'the old whole-list request: swapping the dirty repo for another is refused entirely',
    APP in whole_list and DOCS not in on_chat('chat-one'),
)
added = github_repos.add('chat-one', BRAIN, BRAIN, DOCS)['repos']
check(
    'add attaches ONE more repo and keeps the rest, the dirty one too',
    names(added) == [APP, LIB, DOCS],
)
docs = next(r for r in added if r['full_name'] == DOCS)
check(
    'the added repo gets a worktree for this chat',
    Path(docs['worktree']).is_dir() and docs['branch'] == 'naota/chatone',
)
check('the edits in the dirty repo survive the add', main_py(tree_one) == "print('one')\n")
lookups = app_lookups()
repeat = github_repos.add('chat-one', BRAIN, BRAIN, DOCS)['repos']
check(
    'adding a repo the chat already has changes nothing and asks GitHub nothing about the others',
    names(repeat) == names(added) and app_lookups() == lookups,
)
no_chat = raises(github_repos.add, '', BRAIN, BRAIN, DOCS)
check('add requires a conversation', 'conversation' in no_chat.lower() or 'cuộc' in no_chat)
result = github_repos.detach('chat-one', DOCS, BRAIN)
check(
    'the added repo can be detached again while the dirty one stays',
    result['detached'] and on_chat('chat-one') == [APP, LIB],
)

# "Remove anyway": force takes the repo off a second chat despite unsaved edits; the clone stays.
github_repos.add('chat-force', BRAIN, BRAIN, APP)
tree_force = Path(github_repos.session_repos('chat-force', BRAIN)[0]['worktree'])
(tree_force / 'src' / 'main.py').write_text("print('force')\n", encoding='utf-8')
check(
    'without force the dirty worktree keeps the repo on the chat',
    APP in raises(github_repos.detach, 'chat-force', APP, BRAIN),
)
result = github_repos.detach('chat-force', APP, BRAIN, force=True)
check(
    'with force the repo leaves the chat and its worktree is removed',
    result['detached']
    and not tree_force.exists()
    and not github_repos.session_repos('chat-force', BRAIN),
)
check(
    'force never touches the clone or the worktrees of other chats',
    clone.is_dir() and tree_one.is_dir() and tree_two.is_dir(),
)
git(['checkout', '--', 'src/main.py'], tree_one)
result = github_repos.detach('chat-one', LIB, BRAIN)
check(
    'a clean repo detaches',
    result['detached'] and len(github_repos.session_repos('chat-one', BRAIN)) == 1,
)
check('detaching leaves the clone in place', Path(lib['clone']).is_dir())

# An unpushed commit in chat-two blocks removal from the brain.
for args in (
    ['config', 'user.email', 't@t'],
    ['config', 'user.name', 'T'],
    ['commit', '-qam', 'work'],
):
    git(args, tree_two)
reason = raises(github_repos.remove_from_brain, BRAIN, APP)
check(
    'criterion 3: removal is refused while a commit is unpushed',
    'commit' in reason and str(tree_two) in reason,
)
check('a refused removal keeps the clone', clone.is_dir())
reason = raises(github_repos.remove_from_brain, BRAIN, APP, ['fix CI on chat-two'])
check('removal is refused while a job is running', 'fix CI on chat-two' in reason)
git(['reset', '-q', '--hard', 'origin/main'], tree_two)
removed = github_repos.remove_from_brain(BRAIN, APP)
check('once nothing would be lost the removal goes through', removed['ok'] and not clone.exists())
check('the worktrees of the removed repo are gone', not tree_one.exists() and not tree_two.exists())
check(
    'criterion 3: GitHub was never asked to delete anything',
    not [c for c in fake.calls if c[0] == 'DELETE'],
)
check("the bare repo on 'GitHub' is still there", Path(fake.repos[APP]['bare']).is_dir())
check('chats stop listing the removed repo', not github_repos.session_repos('chat-two', BRAIN))

# Criterion 4: a folder added by hand is never deleted from disk.
mine = tempfile.mkdtemp(prefix='mine-')
coding_store.bo_thu_muc(coding_store.them_thu_muc(mine, brain=BRAIN)['id'])
check(
    'criterion 4: a hand-added folder stays on disk once it leaves the registry',
    Path(mine).is_dir(),
)
check(
    'removing a repo the brain does not have says so',
    'acme/zzz' in raises(github_repos.remove_from_brain, BRAIN, 'acme/zzz'),
)
check(
    'a repo name that looks like a path is refused',
    raises(github_repos.norm_full_name, '../../etc') != '',
)

# === 5. A chat gets deleted ===
tree_z = Path(github_repos.attach('chat-z', BRAIN, BRAIN, [LIB])['repos'][0]['worktree'])
(tree_z / 'new.txt').write_text('x\n', encoding='utf-8')
result = github_repos.forget_session('chat-z')
check(
    'deleting a chat keeps a worktree with unsaved work',
    result['kept'] == [str(tree_z)] and tree_z.is_dir(),
)
(tree_z / 'new.txt').unlink()
result = github_repos.forget_session('chat-z')
check('deleting a chat removes its clean worktree', not result['kept'] and not tree_z.exists())
check('the binding of the deleted chat is gone', coding_store.rang_buoc('chat-z') == {})

# === Picker routes: add one, detach one, and a refusal the dashboard can respond to ===
fake.add_repo('acme/web', files={'README.md': 'web\n'})
fake.add_repo('acme/api', files={'README.md': 'api\n'})
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import routes.github as gh_routes  # noqa: E402

app = FastAPI()
gh_routes.register(app, gh_routes.GitHubDeps(brain_root=lambda b: b))
http = TestClient(app)


def post(path, **form):
    return http.post(f'/github/session/chat-r/{path}', data={'brain': BRAIN, **form})


reply = post('repos', add='acme/web').json()
check(
    'POST /repos with add attaches just that repo',
    reply['ok'] and names(reply['repos']) == ['acme/web'],
)
reply = post('repos', add='acme/api').json()
check(
    'a second add keeps the first one',
    reply['ok'] and names(reply['repos']) == ['acme/web', 'acme/api'],
)
tree_r = Path(reply['repos'][0]['worktree'])
(tree_r / 'README.md').write_text('edited\n', encoding='utf-8')
resp = post('detach', full_name='acme/web')
body = resp.json()
check(
    'a refused detach answers 400 with code, risk and repo alongside the sentence',
    resp.status_code == 400
    and body['ok'] is False
    and body['code'] == 'work_at_risk'
    and body['risk'] == 'dirty'
    and body['full_name'] == 'acme/web'
    and 'acme/web' in body['error'],
)
reply = http.get('/github/session/chat-r', params={'brain': BRAIN}).json()
check(
    'both the refused repo and the other stay on the chat',
    names(reply['repos']) == ['acme/web', 'acme/api'],
)
reply = post('detach', full_name='acme/web', force='1').json()
check(
    "force=1 is the 'remove anyway' of the person",
    reply['ok'] and reply['detached'] and not tree_r.exists(),
)
reply = post('repos', repos='acme/web').json()
check(
    'without add, repos still replaces the whole list (first message of a new chat)',
    reply['ok'] and names(reply['repos']) == ['acme/web'],
)
resp = post('repos', add='acme/none')
check(
    'a failed add explains why, with no code',
    resp.status_code == 400 and 'code' not in resp.json() and 'acme/none' in resp.json()['error'],
)

fake.close()
print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
