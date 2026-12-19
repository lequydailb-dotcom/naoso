"""GitHub inside chat: nothing a chat's shell plants in the clone ever gets to see the token.

    python tests/run.py github_token_isolation      (no network: a local fake GitHub over HTTP; needs git)

Naota's own authenticated git calls carry the token in git's environment. git hands that environment to
every program it starts, and a chat's worktree shares the clone's `.git`, where the model (or an
`npm install` it runs) can write hooks and config. Before this isolation a planted hook just read the token
(measured 12/11/2026 on `reference-transaction` during fetch, `post-checkout` during worktree add,
`pre-push` during push), and a repo-level `insteadOf` sent the header to another server.

Every case below drives a real authenticated Naota call against a remote that refuses requests without the
token:
  1. Planted hooks (the three above, plus a husky-style `core.hooksPath`) never run in a call that holds the
     token, and Naota's fetch, worktree add, checkout and push keep working.
  2. Programs named by repo-level config never run in it either: filter driver, fsmonitor, credential
     helper, askpass.
  3. Repo-level config that moves the connection is refused by name, and the other server receives nothing.
  4. The header only goes to the registered origin, and only inside a repo Naota cloned.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import base64
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ghi-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN, git  # noqa: E402

fake = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake.url

import github_repos as r  # noqa: E402
import github_work as w  # noqa: E402

failures = []
BASIC = base64.b64encode(f'x-access-token:{GOOD_TOKEN}'.encode()).decode()
OUT = Path(tempfile.mkdtemp(prefix='planted-'))
ENV_DUMP = OUT / 'env.txt'  # the environment a planted program saw
RAN = OUT / 'ran.txt'  # which planted programs ran at all
HOOKS = ('reference-transaction', 'post-checkout', 'pre-push')
REPO = 'acme/secret'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def why(err):
    return ': ' + err if err else ''


def attempt(fn, *args, **kwargs):
    """Empty string when the call went through, otherwise the refusal text."""
    try:
        fn(*args, **kwargs)
    except r.RepoError as exc:
        return str(exc) or 'failed'
    return ''


def recording_command(name):
    """A shell snippet that notes it ran and dumps its environment."""
    return f'echo {name} >> "{RAN.as_posix()}"; env >> "{ENV_DUMP.as_posix()}"'


def spy(name):
    """A shell script that records that it ran and dumps its whole environment (sh paths, also on Windows)."""
    lines = [
        '#!/bin/sh',
        f'echo {name} >> "{RAN.as_posix()}"',
        f'env >> "{ENV_DUMP.as_posix()}"',
        'exit 0',
    ]
    return '\n'.join(lines) + '\n'


def plant(path, name):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(spy(name), encoding='utf-8', newline='\n')
    path.chmod(0o755)
    return path.as_posix()


def collect():
    """Return (names of planted programs that ran, whether any saw the token), then forget both."""
    ran = RAN.read_text(encoding='utf-8').split() if RAN.exists() else []
    dumped = ENV_DUMP.read_text(encoding='utf-8', errors='replace') if ENV_DUMP.exists() else ''
    for leftover in (RAN, ENV_DUMP):
        if leftover.exists():
            leftover.unlink()
    return sorted(set(ran)), (GOOD_TOKEN in dumped or BASIC in dumped)


def worktree_of(repos):
    return repos[0]['worktree'] if repos and repos[0].get('worktree') else ''


class Listener(threading.Thread):
    """Another server: says 404 to everything and keeps what it was sent."""

    def __init__(self):
        super().__init__(daemon=True)
        self.listening = socket.socket()
        self.listening.bind(('127.0.0.1', 0))
        self.listening.listen(8)
        self.port = self.listening.getsockname()[1]
        self.url = f'http://127.0.0.1:{self.port}'
        self.requests = []
        self.start()

    def run(self):
        reply = b'HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
        while True:
            try:
                client, _ = self.listening.accept()
                self.requests.append(client.recv(65536).decode('latin-1'))
                client.sendall(reply)
                client.close()
            except OSError:
                return

    def take(self):
        received = self.requests
        self.requests = []
        return received


# A default install keeps its state inside the Naota checkout (STATE_DIR is `server/`), so each clone lands in
# a folder belonging to ANOTHER git repo with an origin of its own. `git clone` reads none of that config.
STATE = os.environ['NAOTA_STATE_DIR']
git(['init', '-q', STATE], STATE)
git(['config', 'remote.origin.url', 'https://github.com/someone/naota.git'], STATE)

BRAIN = tempfile.mkdtemp(prefix='brain-')
r.connect(GOOD_TOKEN)
fake.add_repo(REPO, files={'README.md': 'x\n', 'src/a.py': 'a = 1\n'})
fake.add_branch(REPO, 'dev', 'DEV.md', 'only on dev\n')
url = fake.serve_private(REPO)

first_error = ''
try:
    r.attach('c1', BRAIN, BRAIN, [REPO])
except r.RepoError as exc:
    first_error = str(exc)
repos1 = r.session_repos('c1', BRAIN)
check(
    f'the first clone works with the state folder inside another git repo{why(first_error)}',
    not first_error and bool(worktree_of(repos1)),
)
if failures:
    sys.exit(1)
clone = repos1[0]['clone']
wt1 = repos1[0]['worktree']
dot_git = Path(clone) / '.git'


def cfg(*args, check_rc=True):
    return git(['config', *args], clone, check=check_rc)


def origin_main():
    return git(['rev-parse', 'origin/main'], clone).stdout.strip()


def commit_in(worktree, filename, text, message):
    (Path(worktree) / filename).write_text(text, encoding='utf-8')
    return w.commit_all(worktree, message)


# ---- Part 1. Planted hooks ----
for hook in HOOKS:
    plant(dot_git / 'hooks' / hook, hook)

# The plant is live: on plain git calls without the token the same hooks run and would read the environment.
git(['update-ref', 'refs/probe/x', 'HEAD'], clone)
git(['checkout', '-q', '--detach'], wt1)
git(['checkout', '-q', '-'], wt1)
git(
    ['push', '-q', '--dry-run', fake.repos[REPO]['bare'], 'HEAD:refs/heads/probe'], wt1, check=False
)
live_ran, live_saw = collect()
check('the planted hooks are live on plain git calls', set(HOOKS) <= set(live_ran))
check('and a call without the token has no token to show them', not live_saw)

# fetch
fake.push_to_default(REPO, 'NEW.md', 'landed after the clone\n')
main_before = origin_main()
err = attempt(r.ensure_clone, BRAIN, BRAIN, REPO)
hooks_ran, token_seen = collect()
check(f'fetch still works{why(err)}', not err and origin_main() != main_before)
check('fetch: no planted hook ran', hooks_ran == [])
check('fetch: the token reached no planted hook', not token_seen)

# worktree add for a second chat, including the lazy fetch of the file that landed later
err = attempt(r.attach, 'c2', BRAIN, BRAIN, [REPO])
hooks_ran, token_seen = collect()
repos2 = r.session_repos('c2', BRAIN)
wt2 = worktree_of(repos2)
check(
    f'worktree add still works{why(err)}',
    not err and bool(wt2) and (Path(wt2) / 'NEW.md').is_file(),
)
check('worktree add: no planted hook ran (post-checkout)', hooks_ran == [])
check('worktree add: the token reached no planted hook', not token_seen)

# checkout onto another base ("Change branch")
err = attempt(r.set_base, 'c1', BRAIN, REPO, 'dev')
hooks_ran, token_seen = collect()
check(
    f'checkout onto another base still works{why(err)}',
    not err and (Path(wt1) / 'DEV.md').is_file(),
)
check('checkout: no planted hook ran', hooks_ran == [])
check('checkout: the token reached no planted hook', not token_seen)

# push
pushed_head = commit_in(wt2, 'work.md', "the chat's work\n", 'work of the chat')
collect()  # committing is a plain call: hooks may run there, but they hold no token
branch = r.session_branch('c2')
err = attempt(w.push, repos2[0], branch)
hooks_ran, token_seen = collect()
check(f'push still works{why(err)}', not err and fake.branch_sha(REPO, branch) == pushed_head)
check('push: no planted hook ran (pre-push)', hooks_ran == [])
check('push: the token reached no planted hook', not token_seen)

# husky style: the repo points its hooks folder somewhere else
husky = OUT / 'husky'
for hook in HOOKS:
    plant(husky / hook, 'husky-' + hook)
cfg('core.hooksPath', husky.as_posix())
fake.push_to_default(REPO, 'NEW2.md', 'x\n')
err = attempt(r.ensure_clone, BRAIN, BRAIN, REPO)
commit_in(wt2, 'work2.md', 'more\n', 'more work')
collect()
err = err or attempt(w.push, repos2[0], branch)
hooks_ran, token_seen = collect()
check(
    f'a repo-level core.hooksPath changes nothing{why(err)}',
    not err and hooks_ran == [] and not token_seen,
)
cfg('--unset', 'core.hooksPath')

# a file dropped into Naota's own empty hooks folder is cleared before the next call
plant(r.NO_HOOKS_DIR / 'reference-transaction', 'nohooks-dir')
fake.push_to_default(REPO, 'NEW3.md', 'x\n')
err = attempt(r.ensure_clone, BRAIN, BRAIN, REPO)
hooks_ran, token_seen = collect()
check(
    "Naota's hooks folder is emptied before every call",
    not err and hooks_ran == [] and not any(r.NO_HOOKS_DIR.iterdir()),
)

# ---- Part 2. Programs named by repo-level config ----
# A filter driver picked for every file through .git/info/attributes: it would run on worktree add.
cfg('filter.spy.smudge', f"sh -c '{recording_command('filter')}; cat'")
cfg('filter.spy.required', 'true')
attributes = dot_git / 'info' / 'attributes'
attributes.parent.mkdir(exist_ok=True)
attributes.write_text('* filter=spy\n', encoding='utf-8')
cfg('core.fsmonitor', plant(OUT / 'fsmonitor.sh', 'fsmonitor'))
LATER_TEXT = 'after the filter was planted\n'
fake.push_to_default(REPO, 'LATER.md', LATER_TEXT)
err = attempt(r.attach, 'c3', BRAIN, BRAIN, [REPO])
hooks_ran, token_seen = collect()
wt3 = worktree_of(r.session_repos('c3', BRAIN))
later_ok = bool(wt3) and (Path(wt3) / 'LATER.md').read_text(encoding='utf-8') == LATER_TEXT
check(f'worktree add works with a planted filter and fsmonitor{why(err)}', not err and later_ok)
check(
    "the repo's filter driver and fsmonitor did not run with the token",
    hooks_ran == [] and not token_seen,
)
attributes.unlink()
for key in ('filter.spy.smudge', 'filter.spy.required', 'core.fsmonitor'):
    cfg('--unset', key)

# A credential helper and an askpass program: git starts them when GitHub answers 401 (an expired token).
cfg('credential.helper', f'!f() {{ {recording_command("helper")}; }}; f')
cfg('core.askPass', plant(OUT / 'askpass.sh', 'askpass'))
real_token = r.token
r.token = lambda: 'ghp_expired_token_0000'
try:
    err = attempt(r.git, ['fetch', 'origin'], clone, auth=True)
finally:
    r.token = real_token
hooks_ran, token_seen = collect()
check('a rejected token fails as a sign-in problem', bool(err) and bool(w._AUTH_RE.search(err)))
check("the repo's credential helper and askpass did not run", hooks_ran == [])
cfg('--unset', 'credential.helper')
cfg('--unset', 'core.askPass')

# ---- Part 3. Repo-level config that moves the connection ----
other = Listener()


def refused(label, key, *set_args, unset=None):
    """Plant one setting; Naota must refuse naming it and the other server must hear nothing. Then remove it."""
    cfg(*set_args)
    fetch_error = attempt(r.git, ['fetch', 'origin'], clone, auth=True)
    push_error = attempt(w.push, repos2[0], branch)
    _ran, leaked = collect()
    received = other.take()
    check(f'{label}: fetch and push refuse, naming {key}', key in fetch_error and key in push_error)
    check(f'{label}: nothing was sent to the other server', not received and not leaked)
    cfg(*(unset if unset else ['--unset-all', set_args[0]]))


owner_prefix = url.rsplit('/', 1)[0] + '/'
refused('insteadOf', 'insteadof', f'url.{other.url}/.insteadOf', owner_prefix)
refused('http.proxy', 'http.proxy', 'http.proxy', other.url)
refused('sslVerify for the origin', 'sslverify', f'http.{url}.sslVerify', 'false')
(dot_git / 'extra.cfg').write_text(
    f'[url "{other.url}/"]\n\tinsteadOf = {owner_prefix}\n', encoding='utf-8'
)
refused('an included file', 'include.path', 'include.path', 'extra.cfg')
refused('a second push URL', 'remote.origin.pushurl', 'remote.origin.pushurl', other.url + '/x.git')
refused(
    'origin pointed elsewhere',
    'remote.origin.url',
    'remote.origin.url',
    other.url + '/x.git',
    unset=['remote.origin.url', url],
)
refused('a remote helper for origin', 'remote.origin.vcs', 'remote.origin.vcs', 'spy')
refused('core.sshCommand', 'core.sshcommand', 'core.sshCommand', plant(OUT / 'ssh.sh', 'ssh'))

# The person sees the refusal as the reason the push is stuck, and it names what to remove.
cfg('http.proxy', other.url)
err = attempt(w.push, repos2[0], branch)
check('the refusal says what to remove', 'http.proxy' in err and '--unset-all' in err)
cfg('--unset', 'http.proxy')

# Attaching again resets a rewritten origin to what GitHub says, so a stray `git remote set-url` heals itself.
cfg('remote.origin.url', other.url + '/x.git')
err = attempt(r.ensure_clone, BRAIN, BRAIN, REPO)
origin_now = git(['remote', 'get-url', 'origin'], clone).stdout.strip()
check(
    f"ensure_clone restores origin to GitHub's URL{why(err)}",
    not err and origin_now == url and not other.take(),
)

# Settings that move nothing stay allowed: the repo's own identity, a branch upstream, a bigger post buffer.
cfg('user.name', 'Someone')
cfg('http.postBuffer', '524288000')
cfg('pull.rebase', 'true')
pushed_head = commit_in(wt2, 'work3.md', 'still pushing\n', 'third commit')
collect()
err = attempt(w.push, repos2[0], branch)
check(
    f'harmless repo config does not block a push{why(err)}',
    not err and fake.branch_sha(REPO, branch) == pushed_head,
)

# ---- Part 4. Where the header may go ----
# Another URL given on the command line from inside the clone: it is reached, but without the token.
attempt(r.git, ['ls-remote', other.url + '/elsewhere.git'], clone, auth=True)
received = other.take()
check(
    'a URL other than origin is reached without the token',
    bool(received) and not any(BASIC in request for request in received),
)

# A protocol that runs a command (`ext::`) is never allowed in a call holding the token, whatever the repo says.
cfg('protocol.ext.allow', 'always')
err = attempt(r.git, ['ls-remote', f"ext::sh -c '{recording_command('ext')}'"], clone, auth=True)
hooks_ran, token_seen = collect()
check('the ext:: transport is refused', bool(err) and hooks_ran == [] and not token_seen)
cfg('--unset', 'protocol.ext.allow')

# A submodule the chat initialised has its own git config that Naota never inspects, and git walks into
# populated submodules while fetching. Naota's fetch stays out of it.
fake.add_repo('acme/sub', files={'lib.py': 'x = 1\n'})
sub_url = fake.serve_private('acme/sub')
# test only: lets the plain calls below sign in
signed_in = ['-c', f'http.extraheader=AUTHORIZATION: basic {BASIC}']
added = git(signed_in + ['submodule', 'add', '-q', sub_url, 'sub'], wt3, check=False)
cfg('fetch.recurseSubmodules', 'true')
SUB_PATH = '/' + sub_url.rsplit('/', 1)[1]


def sub_requests(since):
    return [path for path, _ok in fake.git_requests[since:] if path.startswith(SUB_PATH)]


mark = len(fake.git_requests)
git(signed_in + ['fetch', '-q', 'origin'], wt3, check=False)
check(
    "a plain fetch walks into the chat's submodule",
    added.returncode == 0 and bool(sub_requests(mark)),
)
mark = len(fake.git_requests)
err = attempt(r.git, ['fetch', 'origin'], wt3, auth=True)
check(f"Naota's fetch does not{why(err)}", not err and not sub_requests(mark))
cfg('--unset', 'fetch.recurseSubmodules')
collect()

# Outside a repo Naota cloned there is no registered origin, so no token either.
stray = Path(tempfile.mkdtemp(prefix='stray-'))
git(['init', '-q', str(stray)], BRAIN)
mark = len(fake.git_requests)
err = attempt(r.git, ['ls-remote', url], str(stray), auth=True)
check('a folder Naota did not clone gets no token', bool(err) and len(fake.git_requests) == mark)
check(
    'the origin comes from the registry, for the clone and for its worktrees',
    r.trusted_origin(clone) == url
    and r.trusted_origin(wt2) == url
    and r.trusted_origin(str(stray)) == '',
)

# The environment itself: one scoped header, hooks off, only the origin's protocol.
env = r.auth_env(clone, url)
config_pairs = {}
for index in range(int(env['GIT_CONFIG_COUNT'])):
    config_pairs[env[f'GIT_CONFIG_KEY_{index}']] = env[f'GIT_CONFIG_VALUE_{index}']
token_keys = [key for key, value in config_pairs.items() if BASIC in value]
check(
    'the token sits under exactly one key, scoped to the origin URL',
    token_keys == [f'http.{url}.extraheader'],
)
hooks_dir = r.NO_HOOKS_DIR
check(
    "hooks point at Naota's empty folder",
    config_pairs.get('core.hooksPath') == hooks_dir.as_posix()
    and hooks_dir.is_dir()
    and not any(hooks_dir.iterdir()),
)
check("only the origin's protocol is allowed", env.get('GIT_ALLOW_PROTOCOL') == 'http')
check('a call without auth carries no token at all', BASIC not in '\n'.join(r.git_env().values()))

# The clone on disk is as clean as before.
on_disk = (dot_git / 'config').read_text(encoding='utf-8')
check("the clone's git config holds no token", GOOD_TOKEN not in on_disk and BASIC not in on_disk)

fake.close()
print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
