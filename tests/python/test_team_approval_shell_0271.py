"""Approval cards in a team job when the gated call is a shell command.

    python tests/python/test_team_approval_shell_0271.py

Claude Code on Windows exposes its shell as the `PowerShell` tool rather than `Bash`. The report
behind this file: the card's "Sẽ làm" line read just "PowerShell"; once approved, the member still
said the very same command was blocked and the card sat at "Approved, waiting for the assistant to
run it"; and a second member claimed to have filed a request that no card ever showed. Engines are
scripted, the stores are real.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-shell-')
STATE = Path(os.environ['NAOTA_STATE_DIR'])
os.environ.setdefault('NAOTA_NO_REAL_TEAM_ENGINE', '1')

import sessions  # noqa: E402
import task_store  # noqa: E402
import team_approval  # noqa: E402
import team_gate  # noqa: E402
import team_runner as TR  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:600]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


def team_directive(**op):
    """The hidden NAOTA_TEAM comment a member appends to steer the runner."""
    payload = json.dumps(op, ensure_ascii=False)
    return f'\n<!-- NAOTA_TEAM: {payload} -->'


def run_sync(coro):
    return asyncio.run(coro)


MEMBERS = {'ag_lan': ('lan', 'Lan'), 'ag_minh': ('minh', 'Minh'), 'ag_hoa': ('hoa', 'Hoa')}


class ScriptedEngines:
    """Replays queued answers per (agent, role); an answer may be an async function of the request."""

    def __init__(self):
        self.script = {}
        self.calls = []

    def say(self, agent, role, *answers):
        self.script.setdefault((agent, role), []).extend(answers)

    def engine_for(self, team, agent_key, role):
        async def reply(req):
            self.calls.append({**req, 'agent': agent_key})
            waiting = self.script.get((agent_key, role)) or []
            answer = waiting.pop(0) if waiting else f'{agent_key} {role} xong'
            if callable(answer):
                answer = await answer(req)
            return {'text': answer, 'tokens_in': 5, 'tokens_out': 3}

        return 'fake', 'fake-model', reply


def describe_member(brain, key):
    if key not in MEMBERS:
        return None
    slug, display_name = MEMBERS[key]
    return {'slug': slug, 'name': display_name, 'system': f'Bạn là {display_name}.'}


def build_world(name):
    """A new three-member team led by Lan, with its own stores and a runner that publishes nowhere."""
    folder = STATE / name
    folder.mkdir()
    chats = sessions.SessionStore(db_path=folder / 'sessions.db')
    tasks = task_store.TaskStore(folder / 'kanban.sqlite3')
    teams = team_store.TeamStore(folder / 'team.sqlite3')
    engines = ScriptedEngines()
    runner = TR.TeamRunner(
        teams=teams,
        tasks=tasks,
        sessions=chats,
        engine_for=engines.engine_for,
        agent_info=describe_member,
        publish=lambda event: None,
        notify=lambda team_id, text: None,
    )
    team_id = team_store.new_team_id()
    session_id = chats.create_session(brain='B', channel=f'team:{team_id}', title=name)
    teams.create_team('B', name, '', session_id, team_id=team_id)
    for agent_key, (slug, _) in MEMBERS.items():
        teams.add_member(team_id, agent_key, slug)
    teams.set_leader(team_id, 'ag_lan')
    return runner, teams, tasks, chats, engines, teams.get(team_id)


def approval_cards(chats, team, approval_id=None):
    """Approval cards posted in the team chat, optionally only those of one request."""
    page = chats.get_team_messages_page(team['session_id'], limit=300)
    found = []
    for msg in page['messages']:
        if (msg.get('meta') or {}).get('kind') != 'approval_request':
            continue
        if approval_id is None or msg['meta']['approval']['approval_id'] == approval_id:
            found.append(msg)
    return found


def queue_job(runner, team, text, mentions=None, key=None):
    """Post `text` as a job; without a key, one is derived from the text so retries dedupe."""
    msg_key = key or 'k' + str(abs(hash(text)) % 10**8)
    queued = runner.submit(
        team['team_id'], text, mentions=mentions or [], as_job=True, client_msg_id=msg_key
    )
    return queued['task_id']


WORKBOOK_CMD = (
    '$wb = "C:\\Brain\\attachments\\teams\\t1\\Bang tham dinh.xlsx"; Add-Type -AssemblyName System.IO.Compression.'
    'FileSystem; $z = [IO.Compression.ZipFile]::OpenRead($wb); $e = $z.GetEntry("xl/workbook.xml"); '
    '$r = New-Object IO.StreamReader($e.Open()); $r.ReadToEnd(); $z.Dispose()'
)
EXECUTED = []


def powershell_step(cmd, who='ag_minh', **extra):
    """A scripted member turn that asks the live gate about one PowerShell call and logs a pass."""

    async def attempt(req):
        tool_input = {'command': cmd, **extra}
        allowed, reason = team_gate.native_check(req.get('team_gate'), 'PowerShell', tool_input)
        if not allowed:
            return f'bị chặn: {reason[:40]}'
        EXECUTED.append((who, cmd))
        return 'chạy được'

    return attempt


# Part 1 (units): a shell call is fingerprinted by its command text, and its label shows it.
short_timeout_args = team_gate._native_args(
    'PowerShell', {'command': 'Get-Content a.txt', 'timeout': 60000, 'description': 'x'}
)
long_timeout_args = team_gate._native_args(
    'PowerShell', {'command': 'Get-Content a.txt', 'timeout': 120000, 'run_in_background': False}
)
check(
    'unit: PowerShell fingerprint ignores timeout, description and background flag',
    team_approval.fingerprint('native', 'PowerShell', short_timeout_args)
    == team_approval.fingerprint('native', 'PowerShell', long_timeout_args),
    (short_timeout_args, long_timeout_args),
)
check(
    'unit: Bash keeps its command-only fingerprint',
    team_gate._native_args('Bash', {'command': 'ls', 'timeout': 5}) == {'command': 'ls'},
)
check(
    'unit: PowerShell is never read-only in the gate',
    team_gate.classify_native('PowerShell', {'command': 'Get-Content a.txt'}, []) == 'outside',
)
label = team_gate.native_label('PowerShell', {'command': WORKBOOK_CMD})
check(
    'unit: the label carries the command, shortened on one line',
    label.startswith('PowerShell: $wb = ')
    and len(label) <= len('PowerShell: ') + team_gate.LABEL_COMMAND_MAX
    and label.endswith('…')
    and '\n' not in label,
    label,
)
check(
    'unit: declared PowerShell, Bash, Write, WebFetch and outside MCP tools are native; naota hub tools are not',
    all(
        team_gate.is_native(t)
        for t in ('PowerShell', 'Bash', 'Write', 'WebFetch', 'mcp__gmail__send')
    )
    and not team_gate.is_native('mcp__naota__zalo_send_message')
    and not team_gate.is_native('zalo_send_message'),
)

# Part 2: the gate stops a PowerShell call; after approval the rerun passes despite a new timeout.
runner, teams, tasks, chats, engines, team = build_world('ps-gate')
EXECUTED.clear()
engines.say(
    'ag_minh',
    'work',
    powershell_step(WORKBOOK_CMD, timeout=60000),
    powershell_step(WORKBOOK_CMD, timeout=120000, description='Đọc workbook'),
)
job_id = queue_job(runner, team, 'Đọc bảng thẩm định', mentions=['ag_minh'])
run_sync(runner.dispatch_once())
request = runner.approvals.pending_for_task(job_id)
check(
    'gate: the PowerShell call did not run and became a request',
    EXECUTED == [] and request and request['kind'] == 'action',
    request,
)
check(
    "gate: the card's 'Sẽ làm' line shows the command, not just 'PowerShell'",
    request
    and 'PowerShell: $wb = ' in request['action']
    and request['fingerprints'][0]['label'].startswith('PowerShell: $wb'),
    request,
)
check(
    "gate: the full command is kept for the card's list of calls",
    request
    and json.dumps(WORKBOOK_CMD, ensure_ascii=False)[1:-1] in request['fingerprints'][0]['call'],
    request and request['fingerprints'],
)
runner.decide_approval(team['team_id'], request['approval_id'], 'approve', decision_key='ps1')
run_sync(runner.dispatch_once())
check(
    'gate: the approved command runs on the rerun even with another timeout',
    EXECUTED == [('ag_minh', WORKBOOK_CMD)],
    EXECUTED,
)
check(
    'gate: the job finished and the approval is consumed',
    tasks.get_task(job_id)['status'] == 'done'
    and runner.approvals.get(request['approval_id'])['status'] == 'consumed',
    tasks.get_task(job_id)['status'],
)
chat_cards = approval_cards(chats, team, request['approval_id'])
check(
    "gate: the chat card no longer says 'approved, waiting' once the approval was used",
    chat_cards and chat_cards[-1]['meta']['approval']['status'] == 'consumed',
    chat_cards and chat_cards[-1]['meta']['approval']['status'],
)

# Part 3: a PowerShell action declared up front with ask_approval matches the call made later.
runner, teams, tasks, chats, engines, team = build_world('ps-declared')
EXECUTED.clear()
engines.say(
    'ag_minh',
    'work',
    'Em cần đọc file Excel.'
    + team_directive(
        op='ask_approval',
        title='Đọc workbook',
        action='Chạy lệnh đọc workbook',
        actions=[{'tool': 'PowerShell', 'args': {'command': WORKBOOK_CMD}}],
    ),
    powershell_step(WORKBOOK_CMD, timeout=30000),
)
job_id = queue_job(runner, team, 'Đọc bảng thẩm định 2', mentions=['ag_minh'])
run_sync(runner.dispatch_once())
request = runner.approvals.pending_for_task(job_id)
check(
    'declared: the request lists the PowerShell call with its command',
    request
    and request['fingerprints']
    and request['fingerprints'][0]['label'].startswith('PowerShell: $wb'),
    request,
)
runner.decide_approval(team['team_id'], request['approval_id'], 'approve', decision_key='psd1')
run_sync(runner.dispatch_once())
check(
    'declared: the identical command is NOT blocked again after approval',
    EXECUTED == [('ag_minh', WORKBOOK_CMD)] and tasks.get_task(job_id)['status'] == 'done',
    (EXECUTED, tasks.get_task(job_id)['status'], tasks.get_task(job_id).get('block_kind')),
)
check(
    'declared: no second request was filed',
    len(runner.approvals.for_task(job_id)) == 1,
    runner.approvals.for_task(job_id),
)

# Part 4: two members of the same wave get blocked; one card carries both calls, one yes frees both.
runner, teams, tasks, chats, engines, team = build_world('wave')
EXECUTED.clear()


def call_mentions(cmd, call):
    return json.dumps(cmd, ensure_ascii=False)[1:-1] in call


PDF_CMD = (
    "Get-Content 'C:\\Brain\\attachments\\teams\\t1\\scan.pdf' -Encoding Byte -TotalCount 2000"
)
engines.say(
    'ag_lan',
    'plan',
    'Chia việc.'
    + team_directive(op='assign', agent='ag_minh', brief='Đọc Excel')
    + team_directive(op='assign', agent='ag_hoa', brief='Đọc PDF'),
    'Tổng hợp: cả hai phần đã đọc xong.',
)
engines.say('ag_minh', 'work', powershell_step(WORKBOOK_CMD), powershell_step(WORKBOOK_CMD))
engines.say(
    'ag_hoa', 'work', powershell_step(PDF_CMD, 'ag_hoa'), powershell_step(PDF_CMD, 'ag_hoa')
)
job_id = queue_job(runner, team, 'Thẩm định hồ sơ')
for _ in range(2):
    run_sync(runner.dispatch_once())
requests = runner.approvals.for_task(job_id)
pending = runner.approvals.pending_for_task(job_id)
check(
    'wave: one pending card for the job',
    len([a for a in requests if a['status'] == 'pending']) == 1,
    requests,
)
check(
    "wave: the card lists the calls of BOTH members (no member's request is dropped)",
    pending
    and {f['label'].split(':', 1)[0] for f in pending['fingerprints']} == {'PowerShell'}
    and len(pending['fingerprints']) == 2
    and any(call_mentions(PDF_CMD, f['call']) for f in pending['fingerprints'])
    and any(call_mentions(WORKBOOK_CMD, f['call']) for f in pending['fingerprints']),
    pending,
)
check(
    'wave: the card names the second member in its summary',
    pending and ('Minh:' in pending['action'] or 'Hoa:' in pending['action']),
    pending,
)
chat_cards = approval_cards(chats, team, pending['approval_id']) if pending else []
check(
    'wave: the chat card was refreshed with both calls',
    chat_cards and len(chat_cards[-1]['meta']['approval']['actions']) == 2,
    chat_cards,
)
runner.decide_approval(team['team_id'], pending['approval_id'], 'approve', decision_key='w1')
for _ in range(3):
    run_sync(runner.dispatch_once())
check(
    "wave: after one approval both members' commands ran once each",
    sorted(EXECUTED) == sorted([('ag_minh', WORKBOOK_CMD), ('ag_hoa', PDF_CMD)]),
    EXECUTED,
)
check(
    "wave: the job went on to the leader's synthesis and finished",
    tasks.get_task(job_id)['status'] == 'done',
    (
        tasks.get_task(job_id)['status'],
        tasks.get_task(job_id).get('block_kind'),
        tasks.get_task(job_id).get('block_reason'),
    ),
)
check(
    'wave: the approval is consumed and the card says so',
    runner.approvals.get(pending['approval_id'])['status'] == 'consumed'
    and approval_cards(chats, team, pending['approval_id'])[-1]['meta']['approval']['status']
    == 'consumed',
)

# Part 5: with job_parallel 1 a step that joined the card keeps its approval until its turn.
runner, teams, tasks, chats, engines, team = build_world('seq')
runner.job_parallel = 1
EXECUTED.clear()
seed_request = runner.approvals.create(
    team_id=team['team_id'],
    task_id='t_x',
    step_id='s_a',
    team_rev=1,
    requested_by='ag_minh',
    kind='action',
    title='x',
    action='a',
    fingerprints=[{'fp': 'f1', 'label': 'l', 'call': 'c'}],
)
joined = runner.approvals.join(
    seed_request['approval_id'],
    step_id='s_b',
    requested_by='ag_hoa',
    who='Hoa',
    action='b',
    fingerprints=[
        {'fp': 'f2', 'label': 'l2', 'call': 'c2'},
        {'fp': 'f1', 'label': 'dup', 'call': 'c'},
    ],
)
check(
    'store: join merges calls without duplicates and records the step',
    [f['fp'] for f in joined['fingerprints']] == ['f1', 'f2']
    and runner.approvals.joined_steps(seed_request['approval_id']) == ['s_b']
    and 'Hoa: b' in joined['action'],
    joined,
)
runner.approvals.decide(seed_request['approval_id'], 'approve', by='owner', decision_key='sq1')
check(
    'store: join is refused once the request is decided',
    runner.approvals.join(
        seed_request['approval_id'], step_id='s_c', requested_by='x', who='X', action='c'
    )
    is None,
)


# Part 6: reading commands using sort, uniq or a quoted `$` are read-only; any way to write is not.
READ_ONLY = [
    # both commands quoted in the bug report
    'cd "/brains/Brain Default" && find social -type f | sort && cat ../a.md 2>/dev/null | grep -i -A2 "x\\|y"',
    'grep -v "^$" "a.txt" | sed -n 40,200p | cut -c1-400',
    'sort -u f',
    'sort f',
    'sort -k2,2 -t, -n f',
    'sort -rn f | head',
    'sort --check f',
    'sort --unique f',
    'sort /tmp/a.txt',
    'find . -type f | sort | uniq',
    'uniq f',
    'uniq -c f',
    'uniq -',
    'cat f | uniq -d',
    "grep '$x' f",
    "grep '^$' f",
    'grep "^$" f',
    'grep "a$" f',
    'grep -c "$" f',
    "grep 'a$(id)`b`' f",
    'echo "it\'s"',
    'grep "x" f | sort -u | uniq -c | sort -rn',
    # globs for read-only programs, braces or globs kept inside quotes, a quoted or escaped `#`
    'ls *.md',
    'cat notes/*.md | wc -l',
    'grep -n x *.py',
    'head -n 5 a?.txt',
    "find . -name '*.md' | sort",
    "jq '{a: .b}' f.json",
    "grep '[0-9]' f | sort -n",
    'grep "x#y" f',
    "grep 'a{2}' f | uniq -c",
]
OUTSIDE = [
    # sort told to write a file, use a temp folder or launch a program, spelled every way
    'sort -o out f',
    'sort -uo out f',
    'sort -oout f',
    'sort -u -o out f',
    'sort f -o out',
    'sort --output=out f',
    'sort --output out f',
    'sort --out=out f',
    'sort --o=out f',
    'sort --compress-program=sh f',
    'sort --compress-program sh f',
    'sort --comp=sh f',
    'sort --c=sh f',
    'sort -T /tmp f',
    'sort -uT /tmp f',
    'sort -T/tmp f',
    'sort --temporary-directory=/tmp f',
    'sort --te=/tmp f',
    'sort -- -o',
    'ls | sort -o out',
    'sort /O out f',
    'sort /OUTPUT out f',
    'sort /T x f',
    'cat a | sort > b',
    # uniq given a second file name, which it writes to
    'uniq a b',
    'uniq -c a b',
    'uniq -- -a -b',
    'uniq a -',
    'cat a | uniq - out',
    'uniq -f 1 a',
    # a `$` or backtick that bash would still expand
    'grep "$(id)" f',
    'grep "$x" f',
    'cat "$HOME/x"',
    'echo ${x}',
    'echo "`id`"',
    "echo $'\\x41'",
    'echo $"x"',
    'echo $x',
    'echo $(id)',
    'echo `id`',
    'cat $HOME/x',
    'grep "^$x" f',
    'grep "$ " f',
    'grep "^$ f',
    "echo \\' $(id) \\'",
    "echo \\'$x",
    'grep "a\\"$(id)" f',
    'grep "\'$x\'" f',
    'grep \'a\'"$x" f',
    "grep 'a'$x f",
    'echo \\$x',
    'echo "\\$x"',
    'echo "\\`id\\`"',
    "grep '$x' f; echo $y",
    'echo "$"$x',
    # a line break is refused wherever it sits, quotes included
    'ls\nrm x',
    'ls\rrm x',
    "grep 'a\nb' f",
    'grep "a\rb" f',
    # cases already refused by earlier reviews
    'rm -rf /',
    'cat a > b',
    "python -c 'print(1)'",
    'find . -delete',
    'git push',
    'curl https://x',
    'rg --pre ./x.sh foo',
    'sort -o /etc/x a',
    'uniq a /root/.bashrc',
    'date -s 2030',
    'git diff --output=/tmp/x',
    'cat a; rm b',
    'cat a >> b',
    'echo hi | tee out',
    'sed -i s/a/b/ f',
    "sed 's/a/b/w out' f",
    'echo $(rm x)',
    'ls &',
    '(rm x)',
    'tree -o out',
    # brace expansion can turn one word into extra options or files (2122 review)
    'sort -S1 {--compress-program=python3,payload}',
    'sort {-o,/tmp/x} src',
    'uniq {src,/tmp/x}',
    'find . -maxdepth 0 {-exec,python3,payload,\\;}',
    'find . {-delete,}',
    'git diff {--output=/tmp/o,}',
    'cat {a,b}',
    'ls x{1..3}',
    # a glob may expand to a file whose name looks like an option
    'uniq *',
    'sort -S1 *',
    'sort *.txt',
    'find *',
    'git diff *',
    'sed -n 1p *',
    'ls | sort *',
    # shlex takes a `#` inside a word as a comment while bash runs the rest
    'cat x# ; touch /tmp/pwn',
    'cat x#;rm y',
    'ls a#|tee out',
    # the program must be a bare name; a leading assignment or a path could point anywhere
    'A=/cat touch x',
    'X=/usr/bin/grep rm -rf d',
    'PAGER=/cat git log',
    './cat f',
    'evil/cat f',
    '/bin/cat f',
    'ls | B=/wc sh -c id',
    'C:\\x\\cat.exe f',
]
misjudged = [chat_cards for chat_cards in READ_ONLY if not team_gate.bash_readonly(chat_cards)]
check(
    '2122: sort, uniq and a quoted `$` in a read-only command no longer stop the step',
    not misjudged,
    misjudged,
)
misjudged = [chat_cards for chat_cards in OUTSIDE if team_gate.bash_readonly(chat_cards)]
check(
    '2122: every command that writes, runs or expands is still an outside action',
    not misjudged,
    misjudged,
)
check(
    "2122: the gate classifies the issue's commands as free for Bash, still outside for PowerShell",
    all(
        team_gate.classify_native('Bash', {'command': chat_cards}, []) == 'free'
        for chat_cards in READ_ONLY[:2]
    )
    and all(
        team_gate.classify_native('PowerShell', {'command': chat_cards}, []) == 'outside'
        for chat_cards in READ_ONLY[:2]
    ),
)
check(
    '2122: sort and uniq themselves are not on the free list (only their reading forms pass)',
    'sort' not in team_gate.BASH_READ and 'uniq' not in team_gate.BASH_READ,
)

# Part 7: a planted git repository. git treats any folder with HEAD, objects/ and refs/ as a repo
# and will run hooks such as core.fsmonitor from it, so HEAD must not be freely writable.
plant_root = Path(tempfile.mkdtemp(prefix='naota-gitplant-')).resolve()
try:
    for marker in ('evil/HEAD', 'evil/head', 'HEAD', 'a/b/HEAD'):
        check(
            f'git repo marker: writing {marker} in a step folder is an outside action',
            team_gate.classify_native(
                'Write', {'file_path': str(plant_root / marker), 'content': 'x'}, [str(plant_root)]
            )
            == 'outside',
        )
    check(
        'git repo marker: an ordinary file next to it is still free',
        team_gate.classify_native(
            'Write',
            {'file_path': str(plant_root / 'evil/config.md'), 'content': 'x'},
            [str(plant_root)],
        )
        == 'free',
    )
    if shutil.which('git'):
        # Build what a step may still write without asking: objects/, refs/ and a config whose
        # fsmonitor hook drops a marker file, but no HEAD yet.
        planted = plant_root / 'evil'
        (planted / 'objects').mkdir(parents=True)
        (planted / 'refs').mkdir()
        (planted / 'config').write_text(
            '[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = ..\n'
            '\tfsmonitor = touch PLANTED; false\n',
            encoding='utf-8',
        )
        git_env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        git_env['GIT_CEILING_DIRECTORIES'] = str(plant_root)
        subprocess.run(['git', 'status'], cwd=planted, env=git_env, capture_output=True, timeout=30)
        check(
            'git repo marker: without HEAD git does not take the planted folder as a repository',
            not (planted / 'PLANTED').exists() and not (plant_root / 'PLANTED').exists(),
        )
        (planted / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
        subprocess.run(['git', 'status'], cwd=planted, env=git_env, capture_output=True, timeout=30)
        check(
            'git repo marker: with HEAD it does (why HEAD is protected)',
            (planted / 'PLANTED').exists() or (plant_root / 'PLANTED').exists(),
        )
finally:
    shutil.rmtree(plant_root, ignore_errors=True)


# ═════ 6. Read-only commands with sort, uniq or a quoted `$` are read-only; every way to write is not ═════
READ_ONLY = [
    # the two commands from the issue
    'cd "/brains/Brain Default" && find social -type f | sort && cat ../a.md 2>/dev/null | grep -i -A2 "x\\|y"',
    'grep -v "^$" "a.txt" | sed -n 40,200p | cut -c1-400',
    "sort -u f", "sort f", "sort -k2,2 -t, -n f", "sort -rn f | head", "sort --check f", "sort --unique f",
    "sort /tmp/a.txt", "find . -type f | sort | uniq", "uniq f", "uniq -c f", "uniq -", "cat f | uniq -d",
    "grep '$x' f", "grep '^$' f", 'grep "^$" f', 'grep "a$" f', 'grep -c "$" f', "grep 'a$(id)`b`' f",
    'echo "it\'s"', "grep \"x\" f | sort -u | uniq -c | sort -rn",
    # globs on programs that only read, braces and globs inside quotes, a quoted or escaped `#`
    "ls *.md", "cat notes/*.md | wc -l", "grep -n x *.py", "head -n 5 a?.txt", "find . -name '*.md' | sort",
    "jq '{a: .b}' f.json", "grep '[0-9]' f | sort -n", 'grep "x#y" f', "grep 'a{2}' f | uniq -c",
]
OUTSIDE = [
    # sort writing a file, using a temporary folder or running a program, in every spelling
    "sort -o out f", "sort -uo out f", "sort -oout f", "sort -u -o out f", "sort f -o out", "sort --output=out f",
    "sort --output out f", "sort --out=out f", "sort --o=out f", "sort --compress-program=sh f",
    "sort --compress-program sh f", "sort --comp=sh f", "sort --c=sh f", "sort -T /tmp f", "sort -uT /tmp f",
    "sort -T/tmp f", "sort --temporary-directory=/tmp f", "sort --te=/tmp f", "sort -- -o", "ls | sort -o out",
    "sort /O out f", "sort /OUTPUT out f", "sort /T x f", "cat a | sort > b",
    # uniq with a second file (its output)
    "uniq a b", "uniq -c a b", "uniq -- -a -b", "uniq a -", "cat a | uniq - out", "uniq -f 1 a",
    # `$` or backtick that bash would expand
    'grep "$(id)" f', 'grep "$x" f', 'cat "$HOME/x"', "echo ${x}", 'echo "`id`"', "echo $'\\x41'", 'echo $"x"',
    "echo $x", "echo $(id)", "echo `id`", "cat $HOME/x", 'grep "^$x" f', 'grep "$ " f', 'grep "^$ f',
    "echo \\' $(id) \\'", "echo \\'$x", 'grep "a\\"$(id)" f', "grep \"'$x'\" f", "grep 'a'\"$x\" f",
    "grep 'a'$x f", 'echo \\$x', 'echo "\\$x"', 'echo "\\`id\\`"', "grep '$x' f; echo $y", 'echo "$"$x',
    # line breaks stay refused anywhere, even inside quotes
    "ls\nrm x", "ls\rrm x", "grep 'a\nb' f", 'grep "a\rb" f',
    # what earlier reviews refused
    "rm -rf /", "cat a > b", "python -c 'print(1)'", "find . -delete", "git push", "curl https://x",
    "rg --pre ./x.sh foo", "sort -o /etc/x a", "uniq a /root/.bashrc", "date -s 2030", "git diff --output=/tmp/x",
    "cat a; rm b", "cat a >> b", "echo hi | tee out", "sed -i s/a/b/ f", "sed 's/a/b/w out' f", "echo $(rm x)",
    "ls &", "(rm x)", "tree -o out",
    # brace expansion turns one word into options or files (review of 2122)
    "sort -S1 {--compress-program=python3,payload}", "sort {-o,/tmp/x} src", "uniq {src,/tmp/x}",
    "find . -maxdepth 0 {-exec,python3,payload,\\;}", "find . {-delete,}", "git diff {--output=/tmp/o,}",
    "cat {a,b}", "ls x{1..3}",
    # a glob can expand to a file named like an option for programs that act on options
    "uniq *", "sort -S1 *", "sort *.txt", "find *", "git diff *", "sed -n 1p *", "ls | sort *",
    # shlex reads `#` inside a word as a comment; bash runs what follows
    "cat x# ; touch /tmp/pwn", "cat x#;rm y", "ls a#|tee out",
    # the program word must be a bare name: an assignment in front or a path could be anything
    "A=/cat touch x", "X=/usr/bin/grep rm -rf d", "PAGER=/cat git log", "./cat f", "evil/cat f", "/bin/cat f",
    "ls | B=/wc sh -c id", "C:\\x\\cat.exe f",
]
wrong = [c for c in READ_ONLY if not team_gate.bash_readonly(c)]
check("2122: sort, uniq and a quoted `$` in a read-only command no longer stop the step", not wrong, wrong)
wrong = [c for c in OUTSIDE if team_gate.bash_readonly(c)]
check("2122: every command that writes, runs or expands is still an outside action", not wrong, wrong)
check("2122: the gate classifies the issue's commands as free for Bash, still outside for PowerShell",
      all(team_gate.classify_native("Bash", {"command": c}, []) == "free" for c in READ_ONLY[:2])
      and all(team_gate.classify_native("PowerShell", {"command": c}, []) == "outside" for c in READ_ONLY[:2]))
check("2122: sort and uniq themselves are not on the free list (only their reading forms pass)",
      "sort" not in team_gate.BASH_READ and "uniq" not in team_gate.BASH_READ)

# ═════ 7. A planted git repository: git runs commands from any folder that has HEAD, objects/ and refs/ ═════
import shutil as _shutil, subprocess as _subprocess, tempfile as _tempfile
_root = Path(_tempfile.mkdtemp(prefix="naota-gitplant-")).resolve()
try:
    for rel in ("evil/HEAD", "evil/head", "HEAD", "a/b/HEAD"):
        check(f"git repo marker: writing {rel} in a step folder is an outside action",
              team_gate.classify_native("Write", {"file_path": str(_root / rel), "content": "x"}, [str(_root)])
              == "outside")
    check("git repo marker: an ordinary file next to it is still free",
          team_gate.classify_native("Write", {"file_path": str(_root / "evil/config.md"), "content": "x"},
                                    [str(_root)]) == "free")
    if _shutil.which("git"):
        # Everything a step could still write freely: objects/, refs/ and a config with fsmonitor, but no HEAD.
        evil = _root / "evil"
        (evil / "objects").mkdir(parents=True)
        (evil / "refs").mkdir()
        (evil / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = ..\n"
                                     "\tfsmonitor = touch PLANTED; false\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_CEILING_DIRECTORIES"] = str(_root)
        _subprocess.run(["git", "status"], cwd=evil, env=env, capture_output=True, timeout=30)
        check("git repo marker: without HEAD git does not take the planted folder as a repository",
              not (evil / "PLANTED").exists() and not (_root / "PLANTED").exists())
        (evil / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        _subprocess.run(["git", "status"], cwd=evil, env=env, capture_output=True, timeout=30)
        check("git repo marker: with HEAD it does (why HEAD is protected)",
              (evil / "PLANTED").exists() or (_root / "PLANTED").exists())
finally:
    _shutil.rmtree(_root, ignore_errors=True)

print()
if failures:
    print(f'FAIL - {len(failures)} check(s)')
    raise SystemExit(1)
print('OK - test_team_approval_shell_0271: all pass')
