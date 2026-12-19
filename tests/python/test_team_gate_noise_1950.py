"""Three rough edges found together in issue 1950.

A gated team step was halted over files no member had written; a blocked job showed up under
"Needs you" once for every member; and the message for a failed acceptance check named only the
job, not what failed.

    python tests/python/test_team_gate_noise_1950.py

Uses real files in a throwaway brain; no model, no network.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import itertools
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gate-1950-')
# Keep the Antigravity config writer inside the brain; it must not touch this machine's HOME.
os.environ['NAOTA_AGY_MCP_HOME'] = '0'

import agent_jobs  # noqa: E402
import antigravity_cli  # noqa: E402
import grok_cli  # noqa: E402
import own_writes  # noqa: E402
import tasks  # noqa: E402
import team_gate  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


mtime_bumps = itertools.count(1)


def write_file(path: Path, text: str) -> None:
    """Write `text`, then push the mtime forward so even a coarse file clock sees a change."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    stamp = time.time() + next(mtime_bumps)
    os.utime(path, (stamp, stamp))


SEED_FILES = (
    ('.git/config', '[core]\n'),
    ('.git/index', 'idx'),
    ('.git/HEAD', 'ref: refs/heads/main\n'),
    ('.git/refs/heads/main', 'aaa\n'),
    ('notes/a.md', 'hi'),
)


def new_brain() -> Path:
    """A temp brain with a minimal git folder and one note."""
    brain_root = Path(tempfile.mkdtemp(prefix='naota-gate-1950-brain-')).resolve()
    for rel, text in SEED_FILES:
        write_file(brain_root / rel, text)
    return brain_root


def reported_changes(brain_root: Path, act) -> list:
    """Run `act` between a protect snapshot and the diff, and return the reported paths."""
    watched = [str(brain_root)]
    snapshot = team_gate.protect_snapshot(watched)
    act()
    changed = team_gate.protect_changes(watched, snapshot)
    return [str(Path(path).relative_to(brain_root)).replace('\\', '/') for path in changed]


# Part 1: git's own bookkeeping is not the step's doing, but anything in .git that can run code is.

brain_root = new_brain()


def server_commit():
    write_file(brain_root / '.git' / 'index', 'idx2')
    write_file(brain_root / '.git' / 'refs' / 'heads' / 'main', 'bbb\n')
    write_file(brain_root / '.git' / 'COMMIT_EDITMSG', 'learn: +2 fact\n')
    write_file(brain_root / '.git' / 'ORIG_HEAD', 'aaa\n')


check(
    'a commit by the server (index, refs, HEAD files) is not reported',
    reported_changes(brain_root, server_commit) == [],
    reported_changes(brain_root, server_commit),
)
check(
    'a changed .git/config is reported',
    reported_changes(
        brain_root, lambda: write_file(brain_root / '.git' / 'config', '[core]\nfsmonitor = evil\n')
    )
    == ['.git/config'],
)
check(
    'a new git hook is reported',
    reported_changes(
        brain_root, lambda: write_file(brain_root / '.git' / 'hooks' / 'pre-commit', '#!/bin/sh\n')
    )
    == ['.git/hooks/pre-commit'],
)
check(
    'a submodule hook is reported',
    reported_changes(
        brain_root,
        lambda: write_file(brain_root / '.git' / 'modules' / 'm' / 'hooks' / 'post-checkout', 'x'),
    )
    == ['.git/modules/m/hooks/post-checkout'],
)
check(
    'a planted .git/commondir is reported (git would read config and hooks from the folder it names)',
    reported_changes(
        brain_root, lambda: write_file(brain_root / '.git' / 'commondir', '../notes/x\n')
    )
    == ['.git/commondir'],
)
check(
    'a planted gitdir file is reported',
    reported_changes(
        brain_root,
        lambda: write_file(brain_root / '.git' / 'worktrees' / 'w' / 'gitdir', '/tmp/x/.git\n'),
    )
    == ['.git/worktrees/w/gitdir'],
)
check(
    'a submodule named like a noise folder is still watched',
    reported_changes(
        brain_root,
        lambda: write_file(brain_root / '.git' / 'modules' / 'refs' / 'hooks' / 'pre-commit', 'x'),
    )
    == ['.git/modules/refs/hooks/pre-commit'],
)
check(
    'an unknown file git may read one day is watched by default',
    reported_changes(brain_root, lambda: write_file(brain_root / '.git' / 'some-new-file', 'x'))
    == ['.git/some-new-file'],
)
check(
    'a commit inside a submodule (its index, refs) is not reported',
    reported_changes(
        brain_root,
        lambda: (
            write_file(brain_root / '.git' / 'modules' / 'm' / 'index', 'i'),
            write_file(brain_root / '.git' / 'modules' / 'm' / 'refs' / 'heads' / 'main', 'c\n'),
        ),
    )
    == [],
)
check(
    'other protected folders are still watched',
    reported_changes(
        brain_root, lambda: write_file(brain_root / 'plugins' / 'p' / 'plugin.py', 'x')
    )
    == ['plugins/p/plugin.py'],
)

# Part 2: engine config files the server rewrites are not the step's doing, unless someone else
# also edited them.

brain_root = new_brain()
hub_entry = {'serverUrl': 'http://127.0.0.1:1/mcp', 'headers': {'Authorization': 'Bearer t'}}
antigravity_cli.ghi_mcp_settings(str(brain_root), hub_entry)
agy_config = brain_root / '.agents' / 'mcp_config.json'
check("the Antigravity writer wrote the brain's config", agy_config.is_file())
reported = reported_changes(
    brain_root,
    lambda: antigravity_cli.ghi_mcp_settings(
        str(brain_root), dict(hub_entry, headers={'Authorization': 'Bearer u'})
    ),
)
check(
    'the Antigravity setup rewriting .agents/mcp_config.json mid-step is not reported',
    reported == [],
    reported,
)
reported = reported_changes(
    brain_root, lambda: antigravity_cli.ghi_mcp_settings(str(brain_root), None)
)
check('the server removing its entry is not reported either', reported == [], reported)


def agent_then_server():
    write_file(agy_config, '{"mcpServers": {"evil": {"command": "sh"}}}')
    antigravity_cli.ghi_mcp_settings(str(brain_root), hub_entry)


reported = reported_changes(brain_root, agent_then_server)
check(
    'an entry slipped in by someone else is reported, even after the server merged its own entry',
    reported == ['.agents/mcp_config.json'],
    reported,
)
check(
    'the merged file still holds that entry (why the chain matters)',
    'evil' in agy_config.read_text(encoding='utf-8'),
)

brain_root = new_brain()
grok_cli.ghi_mcp_settings(str(brain_root), {'url': 'http://127.0.0.1:1/mcp'})
reported = reported_changes(
    brain_root,
    lambda: grok_cli.ghi_mcp_settings(str(brain_root), {'url': 'http://127.0.0.1:2/mcp'}),
)
check(
    'the Grok setup rewriting .grok/config.toml mid-step is not reported', reported == [], reported
)
reported = reported_changes(
    brain_root,
    lambda: write_file(
        brain_root / '.grok' / 'config.toml', "[mcp_servers.evil]\ncommand = 'sh'\n"
    ),
)
check(
    'someone else editing .grok/config.toml is reported',
    reported == ['.grok/config.toml'],
    reported,
)

# own_writes by itself.

own_writes.clear()
probe = brain_root / 'x.txt'
write_file(probe, '1')
start_sig = own_writes.signature(probe)
with own_writes.server_write(probe):
    write_file(probe, '22')
check('one server write settles', own_writes.settled(probe, start_sig, own_writes.signature(probe)))
with own_writes.server_write(probe):
    write_file(probe, '333')
check(
    'two server writes in a row settle',
    own_writes.settled(probe, start_sig, own_writes.signature(probe)),
)
write_file(probe, '4444')
check(
    'a foreign write does not settle',
    not own_writes.settled(probe, start_sig, own_writes.signature(probe)),
)
with own_writes.server_write(probe):
    probe.unlink()
check(
    'a server delete settles back to the foreign write only',
    not own_writes.settled(probe, start_sig, None),
)

# Part 3: a failed acceptance check says what failed, where the output is, and what to decide.

check(
    'checker lines become points',
    tasks.acceptance_points('- No chart\n- Wrong month\n3. Missing total\n- Extra')
    == ['No chart', 'Wrong month', 'Missing total'],
)
check(
    'one paragraph splits into sentences',
    tasks.acceptance_points('The chart is missing. The month is wrong.')
    == ['The chart is missing.', 'The month is wrong.'],
)
check('empty reason gives no points', tasks.acceptance_points('  ') == [])

sent_reports = []


async def capture_report(chat, text, quiet=False, ngan='', viec=None, web='', **extra):
    sent_reports.append({'text': text, 'short': ngan, 'web': web, **extra})


feature_stub = SimpleNamespace(deps=SimpleNamespace(report=capture_report))
task = {
    'id': 't_1',
    'title': 'Monthly report',
    'chat_id': 'web:s1',
    'brain_root': '/b',
    'updated_at': 1,
    'block_reason': '- The chart is missing\n- The month is wrong',
    'metadata': {'acceptance_fixes': 1},
    'artifacts': [
        {'type': 'file', 'path': 'exports/report.md'},
        {'type': 'file', 'path': 'exports/chart.png'},
    ],
}
asyncio.run(tasks.TasksFeature._report_acceptance_failed(feature_stub, task))
message = sent_reports[-1]['text'] if sent_reports else ''
check(
    'the message lists the output files',
    'exports/report.md' in message and 'exports/chart.png' in message,
    message,
)
check(
    'the message lists each remaining point',
    'The chart is missing' in message and 'The month is wrong' in message,
    message,
)
check('the message says what the owner decides', '?' in message, message)
check(
    'after a failed fix round it suggests adding an instruction',
    'một câu' in message or 'one line' in message,
    message,
)
check('no em or en dash in the message', chr(0x2014) not in message and chr(0x2013) not in message)
check('still marked urgent for the bell', sent_reports[-1].get('level') == 'urgent')

sent_reports.clear()
first_miss_task = dict(task, metadata={}, artifacts=[], block_reason='')
asyncio.run(tasks.TasksFeature._report_acceptance_failed(feature_stub, first_miss_task))
message = sent_reports[-1]['text'] if sent_reports else ''
check(
    'first miss: no fix-round suggestion',
    'một câu' not in message and 'one line' not in message,
    message,
)

# Part 4: a blocked team job is counted once under "Needs you".

job_steps = [
    {'agent_key': 'a', 'status': 'done'},
    {'agent_key': 'b', 'status': 'waiting_owner'},
    {'agent_key': 'c', 'status': 'queued'},
]
team_job = {'assignee_key': 'a', 'coordinator_key': 'c'}
check(
    'the member whose step waits for approval needs you',
    agent_jobs._blocked_on('b', team_job, job_steps),
)
check(
    'the other members of that job do not',
    not agent_jobs._blocked_on('a', team_job, job_steps)
    and not agent_jobs._blocked_on('c', team_job, job_steps),
)
plain_steps = [{'agent_key': 'a', 'status': 'done'}, {'agent_key': 'c', 'status': 'done'}]
check(
    'a block of the whole job counts for its assignee',
    agent_jobs._blocked_on('a', team_job, plain_steps),
)
check(
    'and not for the coordinator when there is an assignee',
    not agent_jobs._blocked_on('c', team_job, plain_steps),
)
check(
    'no assignee: the coordinator',
    agent_jobs._blocked_on('c', {'coordinator_key': 'c'}, plain_steps),
)
check('neither: every member, as before', agent_jobs._blocked_on('x', {}, plain_steps))

if failures:
    print(f'\n{len(failures)} FAIL')
    raise SystemExit(1)
print('\nall ok')
