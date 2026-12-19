"""GitHub repos attached to a project, to an assistant and to a freshly made team (2026-11-15).

    python tests/run.py project_repos      (offline: a local fake GitHub and bare repos as remotes; git required)

The owner asked on 15/11/2026: "ở chức năng project cũng có khả năng thêm repo để dễ dàng tạo các dự án code, hoặc cả trong tài liệu
của agent và team cũng có khả năng thêm repo". Each point below has a plausible wrong version:

1. A project keeps its repos in a separate `project_repos` table, not in a new `projects` column,
   because the qualified native trial reads exact column lists. Deleting the project drops that
   list but never a clone or the branch a chat made.
2. An assistant keeps its repos inside its own file (`assets.repos`). Every file or link edit
   rebuilds `assets` through one helper, and the repos have to survive that.
3. Adding a repo validates and clones it straight away, so an inheriting chat only adds a worktree.
4. A chat inherits each repo exactly once. A repo the person detached stays detached, a repo the
   project gains later still arrives, a failed attach is retried on the next turn, and seeding
   never detaches anything.
5. Seeding happens before the engine looks at the chat folder, so even turn one runs in the repo.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-projrepo-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from _fake_github import FakeGitHub, GOOD_TOKEN  # noqa: E402

fake_hub = FakeGitHub()
os.environ['NAOTA_GITHUB_API'] = fake_hub.url
brain_path = Path(tempfile.mkdtemp(prefix='naota-projrepo-brain-')).resolve()

import main  # noqa: E402
import agent_assets  # noqa: E402
import coding_store  # noqa: E402
import github_repos  # noqa: E402
import sessions  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed_labels = []


def check(name, condition, detail=''):
    marker = 'ok   ' if condition else 'FAIL '
    suffix = f'  [{str(detail)[:400]}]' if detail and not condition else ''
    print(marker + name + suffix)
    if not condition:
        failed_labels.append(name)


def run_async(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def full_names(rows):
    return [row['full_name'] for row in rows]


def chat_repo_names(chat_id):
    return full_names(github_repos.session_repos(chat_id, brain))


class RecordingSocket:
    """Stands in for the chat websocket and keeps every JSON frame it is sent."""

    def __init__(self):
        self.frames = []

    async def send_text(self, text):
        self.frames.append(json.loads(text))


def seed_turn(row, persona=None):
    socket = RecordingSocket()
    run_async(main._seed_chat_repos(socket, row, brain, persona))
    return socket.frames


fake_hub.add_repo('acme/app', files={'README.md': 'app\n', 'src/main.py': "print('hi')\n"})
fake_hub.add_repo('acme/lib', default_branch='trunk')
fake_hub.add_repo('acme/web')
github_repos.connect(GOOD_TOKEN)
client = TestClient(main.app, base_url='http://127.0.0.1')
store = main.get_store()
brain = str(brain_path)
repo_cap = sessions.PROJECT_REPOS_MAX

# --- 1. The project list in sessions.project_repos ------------------------------------------
project = store.create_project('Code', brain=brain)
change = store.set_project_repos(project, ['acme/app', 'ACME/app', ' acme/lib '])
check(
    'each repo is stored once regardless of letter case or spaces',
    store.project_repo_names(project) == ['acme/app', 'acme/lib']
    and change['added'] == ['acme/app', 'acme/lib']
    and change['removed'] == [],
    change,
)
change = store.set_project_repos(project, ['acme/lib', 'acme/web'])
check(
    'a second set reports adds and removals and keeps the surviving order',
    store.project_repo_names(project) == ['acme/lib', 'acme/web']
    and change == {'added': ['acme/web'], 'removed': ['acme/app']},
    change,
)
check(
    'get_project_full includes the repo list',
    full_names(store.get_project_full(project)['repos']) == ['acme/lib', 'acme/web'],
)
store.set_project_repos(project, [f'acme/r{i}' for i in range(repo_cap + 3)])
check(
    'no more than PROJECT_REPOS_MAX repos are kept',
    len(store.project_repo_names(project)) == repo_cap,
)
store.set_project_repos(project, [])
check('setting an empty list clears everything', store.project_repo_names(project) == [])
doomed = store.create_project('Gone', brain=brain)
store.set_project_repos(doomed, ['acme/app'])
store.delete_project(doomed)
check('a deleted project leaves no repo rows', store.list_project_repos(doomed) == [])
project_columns = {info[1] for info in store._read('PRAGMA table_info(projects)')}
check(
    '`projects` gained no repos column (the trial reads exact column lists)',
    'repos' not in project_columns,
    project_columns,
)


# --- 2. The drawer route for a project validates and clones on the spot ---------------------
def post_project_repos(project_id, value):
    return client.post(f'/projects/{project_id}/repos', data={'repos': value})


reply = post_project_repos(project, 'acme/app')
check(
    'POST /projects/<id>/repos saves the repo',
    reply.status_code == 200 and full_names(reply.json()['repos']) == ['acme/app'],
    reply.text,
)
clone = github_repos.find(brain, 'acme/app')
check(
    'the clone exists immediately, so a chat just adds a worktree',
    bool(clone) and Path(clone['path']).is_dir(),
)
reply = post_project_repos(project, 'acme/app,acme/missing')
check(
    'an unknown GitHub repo is refused with its name in the error and nothing saved',
    reply.status_code == 400
    and 'acme/missing' in reply.json().get('error', '')
    and store.project_repo_names(project) == ['acme/app'],
    reply.text,
)
reply = post_project_repos(project, 'acme/app,acme/lib')
check(
    'adding another repo keeps the earlier one',
    reply.status_code == 200 and store.project_repo_names(project) == ['acme/app', 'acme/lib'],
    reply.text,
)
over_cap = ','.join(f'acme/x{i}' for i in range(repo_cap + 1))
check('a list over the cap is refused', post_project_repos(project, over_cap).status_code == 400)
check('a missing project answers 404', post_project_repos('nope', 'acme/app').status_code == 404)

# --- 3. The assistant list stored as assets.repos in its file --------------------------------
agents_dir = brain_path / 'agents'
agents_dir.mkdir(exist_ok=True)
coder_file = agents_dir / 'lap-trinh.md'
coder_file.write_text(
    '---\nname: Lập trình\nrole: Viết code\n---\nViết code gọn, có test.\n', encoding='utf-8'
)
(brain_path / 'docs').mkdir(exist_ok=True)
(brain_path / 'docs' / 'quy-uoc.md').write_text('Quy ước code\n', encoding='utf-8')


def coder_meta():
    return main._read_md(coder_file)[0]


def edit_coder(change_fn):
    return main._agent_assets_sua(brain, 'lap-trinh', change_fn)


reply = client.post('/agents/lap-trinh/assets/repos', data={'repos': 'acme/lib', 'brain': brain})
meta = coder_meta()
check(
    "POST /agents/<slug>/assets/repos records the repo in the assistant's file",
    reply.status_code == 200
    and agent_assets.repo_names(meta) == ['acme/lib']
    and full_names(reply.json()['repos']) == ['acme/lib'],
    reply.text,
)
check(
    'the file body and the other front matter keys stay as they were',
    'Viết code gọn, có test.' in coder_file.read_text(encoding='utf-8')
    and meta.get('role') == 'Viết code',
)
doc_id, doc_error = edit_coder(lambda m: agent_assets.them_file(m, 'docs/quy-uoc.md'))
edit_coder(lambda m: agent_assets.them_link(m, 'https://example.com/style'))
meta = coder_meta()
check(
    'file and link edits rebuild `assets` without dropping the repos',
    doc_id
    and doc_error is None
    and agent_assets.repo_names(meta) == ['acme/lib']
    and len(agent_assets.doc(meta)['files']) == 1
    and len(agent_assets.doc(meta)['links']) == 1,
    meta,
)
edit_coder(lambda m: agent_assets.go_file(m, doc_id))
check(
    'removing the file keeps the repos as well',
    agent_assets.repo_names(coder_meta()) == ['acme/lib'],
)
listing = client.get('/agents/lap-trinh/assets', params={'brain': brain}).json()
check(
    'GET /agents/<slug>/assets returns the repos',
    full_names(listing.get('repos') or []) == ['acme/lib'],
    listing,
)
unknown_agent = client.post('/agents/nope/assets/repos', data={'repos': 'acme/lib', 'brain': brain})
check('a missing assistant answers 404', unknown_agent.status_code == 404)

messy_meta = {
    'name': 'x',
    'assets': {
        'files': [],
        'links': [],
        'repos': [
            {'full_name': 'acme/app', 'added_at': 5},
            'acme/web',
            {'full_name': 'no-slash'},
            7,
            {'full_name': 'ACME/APP'},
        ],
    },
}
check(
    'repos() drops malformed rows and duplicates and keeps the oldest first',
    full_names(agent_assets.repos(messy_meta)) == ['acme/app', 'acme/web'],
)
updated_meta, change = agent_assets.set_repos(messy_meta, ['acme/web', 'acme/lib'])
check(
    'set_repos reports the change and a kept repo keeps its added time',
    change == {'added': ['acme/lib'], 'removed': ['acme/app']}
    and agent_assets.repo_names(updated_meta)[0] == 'acme/web',
)
bare_meta, _ = agent_assets.set_repos({'name': 'x'}, [])
check('with nothing attached the `assets` key disappears', 'assets' not in bare_meta)
try:
    agent_assets.set_repos({}, [f'a/b{i}' for i in range(agent_assets.REPOS_MAX + 1)])
    check('more than REPOS_MAX raises', False)
except ValueError:
    check('more than REPOS_MAX raises', True)

# --- 4. A chat inherits repos once (github_repos.seed_session with real git) ------------------
chat = 'chat-proj-one'


def seed(chat_id, repos):
    return github_repos.seed_session(chat_id, brain, brain, repos)


result = seed(chat, ['acme/app'])
check(
    "turn one attaches the project's repo",
    result == {'attached': ['acme/app'], 'failed': []},
    result,
)
chat_dir = coding_store.cwd_cua_phien(chat)
check(
    'the chat gets its own worktree on its own branch',
    chat_dir
    and Path(chat_dir).is_dir()
    and chat_dir != github_repos.find(brain, 'acme/app')['path']
    and github_repos.session_repos(chat, brain)[0]['branch'] == github_repos.session_branch(chat),
)
check('the next turn changes nothing', seed(chat, ['acme/app']) == {'attached': [], 'failed': []})
result = seed(chat, ['acme/app', 'acme/lib'])
check(
    'a repo added to the project later shows up on the following turn',
    result['attached'] == ['acme/lib'] and chat_repo_names(chat) == ['acme/app', 'acme/lib'],
    result,
)
check('the main folder of the chat stays put', coding_store.cwd_cua_phien(chat) == chat_dir)
github_repos.detach(chat, 'acme/lib', brain)
seed(chat, ['acme/app', 'acme/lib'])
check('a repo detached by the person is not brought back', chat_repo_names(chat) == ['acme/app'])
result = seed(chat, ['acme/app', 'acme/missing'])
check(
    'a failing repo is reported, not recorded as given, and binds nothing',
    result['attached'] == []
    and full_names(result['failed']) == ['acme/missing']
    and 'acme/missing' not in github_repos.seeded(chat)
    and chat_repo_names(chat) == ['acme/app'],
    result,
)

pinned_dir = Path(tempfile.mkdtemp(prefix='naota-projrepo-plain-')).resolve()
pinned_folder = coding_store.them_thu_muc(str(pinned_dir), brain=brain, ten='plain')
coding_store.dat_rang_buoc('chat-pinned', thu_muc_ids=[pinned_folder['id']])
seed('chat-pinned', ['acme/web'])
check(
    'a folder pinned to the chat remains its main folder',
    coding_store.cwd_cua_phien('chat-pinned') == str(pinned_dir)
    and chat_repo_names('chat-pinned') == ['acme/web'],
)
github_repos.attach('chat-picked', brain, brain, ['acme/app'])
result = seed('chat-picked', ['acme/app'])
check(
    'a repo already chosen in the composer is just noted as given',
    result['attached'] == [] and 'acme/app' in github_repos.seeded('chat-picked'),
)
github_repos.forget_session('chat-picked')
check('forgetting a chat clears its seeded list', github_repos.seeded('chat-picked') == [])

# --- 5. The turn attaches project and assistant repos before the engine runs ------------------
store.set_project_repos(project, ['acme/app', 'acme/lib'])
frames = seed_turn({'id': 'chat-turn-one', 'project_id': project})
check(
    'a project chat turn attaches the project repos',
    chat_repo_names('chat-turn-one') == ['acme/app', 'acme/lib'],
)
check(
    'a status frame tells the person what is going on',
    [f['type'] for f in frames] == ['status'],
    frames,
)
frames = seed_turn({'id': 'chat-turn-one', 'project_id': project})
check('a later turn with nothing new stays silent', frames == [], frames)
seed_turn({'id': 'chat-agent-one'}, ('agent', 'lap-trinh'))
check(
    "a one-to-one chat with the assistant receives the assistant's repos",
    chat_repo_names('chat-agent-one') == ['acme/lib'],
)
frames = seed_turn({'id': 'chat-plain'})
check(
    'a chat with neither project nor assistant is not touched',
    frames == [] and chat_repo_names('chat-plain') == [],
)
broken_project = store.create_project('Bad', brain=brain)
store.set_project_repos(broken_project, ['acme/missing'])
frames = seed_turn({'id': 'chat-bad', 'project_id': broken_project})
check(
    'a failed attach is reported in one system line and the turn goes on',
    [f['type'] for f in frames] == ['status', 'system'] and 'acme/missing' in frames[-1]['content'],
    frames,
)

main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
turn_src = main_src[main_src.index('async def _turn_pick_route(t):') :]
seed_pos = turn_src.index('await _seed_chat_repos(t.ws, t.row, t.brain, t.persona)')
check(
    'seeding comes before the route pick and before any engine reads the chat folder',
    seed_pos < turn_src.index('_chat_provider_for_session(t.mcfg, t.row)')
    and seed_pos < turn_src.index('_cwd_luot_chat(t.row, t.brain)'),
)


# --- 6. The dashboard side ------------------------------------------------------------------
def dashboard_file(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


sessions_ui = dashboard_file('sessions-ui.js')
check(
    'only the project and assistant drawers get a repo section',
    "function drawerHasRepos() {\n\t\treturn drawerMode === 'project' || drawerMode === 'agent';"
    in sessions_ui
    and "withRepos ? modeButton('repo', " in sessions_ui
    and 'data-mode="${mode}"' in sessions_ui
    and 'repoListHtml(data)' in sessions_ui,
)
check(
    'the drawer saves to <route>/repos via the team picker',
    "postAsset('/repos', { repos: (repoList || []).join(',') })" in sessions_ui
    and 'window.NaotaTeamGithub.panel(boxEl, {' in sessions_ui
    and 'save: storeRepos' in sessions_ui,
)
check(
    'pages without the picker load it when needed',
    "window.NaotaNapCham.cho('teams')" in sessions_ui,
)
team_github = dashboard_file('team-github.js')
# The list comes from github-connect.js; a project still saves the chosen names through opts.save.
check(
    'the team picker can hand its choice to a caller other than a chat',
    'Promise.resolve(opts.save(names))' in team_github
    and re.search(r'if \(opts\.save\) \{\s*var now = chosen\(\);\s*return store\(', team_github)
    is not None
    and re.search(r'if \(opts\.save\) \{\s*return store\(', team_github) is not None,
)
teams_js = dashboard_file('teams.js')
check(
    'a newly created team is linked to the repos chosen in the create dialog',
    'linkReposToNewTeam(resp.j.team, repoList, wasMissed > 0)' in teams_js
    and re.search(r"fetch\('/github/session/' \+ qv\(sessId\) \+ '/repos'", teams_js) is not None,
)
new_keys = (
    'proj.mode_repo',
    'proj.repos_group',
    'proj.repo_remove',
    'proj.repo_note',
    'proj.err_repo',
    'ags.repo_remove',
    'ags.repo_note',
)
for lang in ('vi', 'en'):
    strings = json.loads(dashboard_file(f'i18n/{lang}.json'))
    check(
        f'{lang}: all new keys have text',
        all(strings.get(key) for key in new_keys),
        [key for key in new_keys if not strings.get(key)],
    )
    check(
        f'{lang}: the new texts contain no long dash',
        not any(chr(0x2014) in strings[key] or chr(0x2013) in strings[key] for key in new_keys),
    )

fake_hub.close()
print()
if failed_labels:
    print(f'FAIL {len(failed_labels)}: ' + '; '.join(failed_labels))
    raise SystemExit(1)
print('ALL PASS')
