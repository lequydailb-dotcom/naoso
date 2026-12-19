"""Checks for server/learned_mirror.py: copying learned knowledge into the brain folder.

Run with `python tests/run.py learned_mirror`. Needs no network; one check uses git when the
machine has it.

The reply-policy judge of each chatbot and the lessons of each agent are kept in SQLite files
under STATE_DIR, keyed by random ids that only mean something on this machine. The mirror writes
them to `<brain>/Naota/learned/` as JSON, keeps anything quoting a customer chat in a separate
`*.private.json` file (the GitHub backup leaves those out), and on a new machine (empty
STATE_DIR, same brain folder, a new bot id and a new agent key) reads them back exactly once.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

FIRST_STATE = tempfile.mkdtemp(prefix='naota-lm-a-')
BRAINS_HOME = tempfile.mkdtemp(prefix='naota-lm-brains-')
os.environ['NAOTA_STATE_DIR'] = FIRST_STATE
os.environ['BRAINS_DIR'] = BRAINS_HOME
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import agent_judge_store  # noqa: E402
import agent_lessons  # noqa: E402
import chatbot_reply_policy_store as policy  # noqa: E402
import chatbot_store  # noqa: E402
import config  # noqa: E402
import git_brain  # noqa: E402
import learned_mirror  # noqa: E402
import resonance_store  # noqa: E402
import team_store  # noqa: E402

failures = []

SHOP = Path(BRAINS_HOME) / 'Shop'
SHOP.mkdir(parents=True)
SHOP_ROOT = str(SHOP.resolve())
MIRROR = SHOP / 'Naota' / 'learned'
T0 = 1_800_000_000.0
CUSTOMER_LINE = 'customer asks about shipping price to Hanoi'
QUIET_LESSON = 'Stay quiet when two customers talk to each other'
BOT_JSON = MIRROR / 'bots' / 'shop-bot.json'
BOT_PRIVATE = MIRROR / 'bots' / 'shop-bot.private.json'
AGENT_JSON = MIRROR / 'agents' / 'sales.json'
AGENT_PRIVATE = MIRROR / 'agents' / 'sales.private.json'


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  [{detail}]'
    print(line)
    if not passed:
        failures.append(label)


def move_to_machine(state_dir):
    """Repoint the stores at a different STATE_DIR, as if the brain were opened elsewhere."""
    config.STATE_DIR = Path(state_dir)
    chatbot_store.STORE_PATH = Path(state_dir) / 'chatbots.json'
    learned_mirror._cache.clear()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def text_of(path):
    return path.read_text(encoding='utf-8')


def json_of(path):
    return json.loads(text_of(path))


def new_bot(name='Shop Bot'):
    bot_id, error = chatbot_store.create_bot(
        {'name': name, 'agent_slug': 'sales', 'brain': SHOP_ROOT}
    )
    assert bot_id, error
    return bot_id


def sqlite_files(folder):
    return sorted(name for name in os.listdir(folder) if name.endswith('.sqlite3'))


def owner_of_shop():
    return resonance_store.Principal('owner', 'owner', SHOP_ROOT)


def teach_agent(store, key, scope, text, kind='method', at=None):
    extra = {} if at is None else {'at': at}
    return agent_lessons.add(
        store, agent_key=key, scope=scope, kind=kind, text=text, source='self', **extra
    )


# Part 1: a bot that has learned nothing leaves no trace on disk.
first_bot = new_bot()
learned_mirror.sync_all()
check('empty bot: the Naota/learned folder is not created', not MIRROR.exists())
check(
    'empty bot: sync opens no SQLite store',
    sqlite_files(FIRST_STATE) == [],
    sqlite_files(FIRST_STATE),
)
check(
    'empty bot: no mirror state file in STATE_DIR',
    not (Path(FIRST_STATE) / learned_mirror.STATE_NAME).exists(),
)

# Part 2: what the bot learned is split into a backed-up file and a private one.
policy.set_role_profile(first_bot, 'Sales role written from the Agent text', 'hash1', T0)
policy.set_tuning(first_bot, 'threshold', '0.6', T0)
policy.add_lesson(first_bot, QUIET_LESSON, T0, source='')
policy.set_offset(first_bot, 'group-1', 0.9, T0)  # the store caps this at 0.25
policy.add_case(
    first_bot,
    '',
    'bootstrap example from the agent',
    {'q': 1},
    'reply',
    'role',
    'bootstrap',
    1.0,
    now=T0,
)
policy.add_case(
    first_bot, 'group-1', CUSTOMER_LINE, {'q': 1}, 'reply', 'missed', 'auto', 1.0, now=T0
)
policy.add_case(
    first_bot,
    'group-1',
    'owner taught: answer price questions',
    {},
    'reply',
    'owner',
    'owner',
    1.5,
    now=T0,
)
report = learned_mirror.sync_all()
check('the backed-up bot file is written', BOT_JSON.is_file(), report)
check('the private bot file is written', BOT_PRIVATE.is_file(), report)
shared = json_of(BOT_JSON)
private = json_of(BOT_PRIVATE)
first_offset = shared['threshold_offsets'][0]
check(
    'backed-up bot file holds role profile, tuning, lessons and offsets',
    shared['role_profile']['agent_hash'] == 'hash1'
    and shared['tuning'] == {'threshold': '0.6'}
    and [lesson['text'] for lesson in shared['lessons']] == [QUIET_LESSON]
    and first_offset['chat_id'] == 'group-1'
    and first_offset['offset'] == 0.25,
)
check(
    'backed-up bot file keeps only the bootstrap case',
    [case['source'] for case in shared['cases']] == ['bootstrap'],
    shared['cases'],
)
check('backed-up bot file quotes no customer chat', CUSTOMER_LINE not in text_of(BOT_JSON))
check(
    'private bot file holds the chat cases (auto and owner) and not the bootstrap one',
    sorted(case['source'] for case in private['cases']) == ['auto', 'owner']
    and CUSTOMER_LINE in [case['text'] for case in private['cases']],
)
check('backed-up bot file has no machine-local bot id', first_bot not in text_of(BOT_JSON))

# Part 3: a second sync with nothing new must not touch the files.
shared_digest, private_digest = digest(BOT_JSON), digest(BOT_PRIVATE)
shared_mtime = BOT_JSON.stat().st_mtime_ns
report = learned_mirror.sync_all()
check('nothing new: sync reports no writes', not report.get('wrote'), report)
check(
    'nothing new: both files keep their bytes and mtime',
    digest(BOT_JSON) == shared_digest
    and digest(BOT_PRIVATE) == private_digest
    and BOT_JSON.stat().st_mtime_ns == shared_mtime,
)

# Part 4: what an agent learned, in a direct chat and inside a team.
goals = resonance_store.GoalStore(Path(FIRST_STATE) / 'resonance.sqlite3')
teams = team_store.TeamStore(Path(FIRST_STATE) / 'team.sqlite3')
first_team = teams.create_team(SHOP_ROOT, 'Launch', '', 'sess-a')['team_id']
first_key = goals.agent_register(owner_of_shop(), 'sales')['agent_key']
teach_agent(goals, first_key, f'dm:{first_key}', 'Answer in short bullets', at=T0)
disliked = teach_agent(goals, first_key, f'dm:{first_key}', 'Use a formal tone', at=T0 + 1)
agent_lessons.revoke(goals, disliked, by='owner', reason='owner disliked it', at=T0 + 2)
teach_agent(
    goals,
    first_key,
    f'team:{first_team}',
    'Wait for the leader in Launch',
    kind='collab',
    at=T0 + 3,
)
with goals._Tx(goals) as tx:
    goals._insert_lesson(
        tx, SHOP_ROOT, first_key, 'presentation', 'length', 'full', 'short', 'active', T0
    )
judges = agent_judge_store.JudgeStore(Path(FIRST_STATE) / agent_judge_store.STORE_NAME)
judges.upsert_profile(first_key, role_text='Sales helper', eagerness='high', source='owner', now=T0)
judges.set_offset(first_key, f'dm:{first_key}', 0.1, now=T0)
judges.add_case(
    first_key,
    f'team:{first_team}',
    text_sha='abc123',
    features={'excerpt': 'team chat line'},
    label='speak',
    weight=1.0,
    decision_id=None,
    source='owner',
    now=T0,
)
learned_mirror.sync_all()
check('the agent file is written', AGENT_JSON.is_file())
agent_shared = json_of(AGENT_JSON)
scope_status = sorted((lesson['scope'], lesson['status']) for lesson in agent_shared['lessons'])
check(
    'agent file: dm and team scopes made portable, the revoked lesson kept',
    scope_status == [('dm', 'active'), ('dm', 'revoked'), ('team-name:Launch', 'active')],
    scope_status,
)
agent_text = text_of(AGENT_JSON)
check(
    'agent file has neither the agent key nor the team id',
    first_key not in agent_text and first_team not in agent_text,
)
check(
    'agent file: presentation lesson and judge profile',
    agent_shared['presentation'][0]['to_value'] == 'short'
    and agent_shared['judge']['profile']['eagerness'] == 'high',
)
check(
    'judge cases quoting team chat go only to the private agent file',
    AGENT_PRIVATE.is_file()
    and 'team chat line' in text_of(AGENT_PRIVATE)
    and 'team chat line' not in text_of(AGENT_JSON),
)

# Part 5: two bots sharing one slug in a brain cannot be told apart, so neither is mirrored.
twin_one = new_bot('Twin')
twin_two = new_bot('Twin')
policy.add_lesson(twin_one, 'twin lesson', T0)
learned_mirror.sync_all()
check('shared slug: no twin file written', not (MIRROR / 'bots' / 'twin.json').exists())
for twin in (twin_two, twin_one):
    chatbot_store.delete_bot(twin)
shared_bytes_before_move = BOT_JSON.read_bytes()

# Part 6: open the same brain folder on a new machine with an empty STATE_DIR.
SECOND_STATE = tempfile.mkdtemp(prefix='naota-lm-b-')
move_to_machine(SECOND_STATE)
learned_mirror.sync_all()
check(
    'new machine before any bot exists: no store opened',
    sqlite_files(SECOND_STATE) == [],
    sqlite_files(SECOND_STATE),
)
check(
    'new machine: the mirror files stay as they were',
    BOT_JSON.read_bytes() == shared_bytes_before_move and BOT_PRIVATE.is_file(),
)
second_teams = team_store.TeamStore(Path(SECOND_STATE) / 'team.sqlite3')
second_team = second_teams.create_team(SHOP_ROOT, 'Launch', '', 'sess-b')['team_id']
second_bot = new_bot()  # creating the bot pulls the mirror in
check('the recreated bot gets a new id', second_bot != first_bot)
check(
    'restored: bot lessons',
    [lesson['text'] for lesson in policy.list_lessons(second_bot)] == [QUIET_LESSON],
)
check('restored: bot tuning', policy.get_tuning(second_bot) == {'threshold': '0.6'})
restored_offsets = policy.list_offsets(second_bot)
check(
    'restored: the threshold offset keeps its timestamp',
    len(restored_offsets) == 1
    and restored_offsets[0]['chat_id'] == 'group-1'
    and restored_offsets[0]['offset'] == 0.25
    and restored_offsets[0]['updated_ts'] == T0,
    restored_offsets,
)
check(
    'restored: role profile',
    (policy.get_role_profile(second_bot) or {}).get('agent_hash') == 'hash1',
)
check(
    'restored: the bootstrap case plus both private cases',
    policy.count_cases(second_bot, 'bootstrap') == 1
    and policy.count_cases(second_bot, 'auto') == 1
    and policy.count_cases(second_bot, 'owner') == 1,
)
second_goals = resonance_store.GoalStore(Path(SECOND_STATE) / 'resonance.sqlite3')
second_key = second_goals.agent_register(owner_of_shop(), 'sales')['agent_key']
check('the re-registered agent gets a new key', second_key != first_key)
second_lessons = agent_lessons.lessons(second_goals, second_key, status=None)
restored_lessons = sorted(
    (lesson['scope'], lesson['status'], lesson['text']) for lesson in second_lessons
)
check(
    'restored: agent lessons point at the new key and the new team',
    restored_lessons
    == [
        (f'dm:{second_key}', 'active', 'Answer in short bullets'),
        (f'dm:{second_key}', 'revoked', 'Use a formal tone'),
        (f'team:{second_team}', 'active', 'Wait for the leader in Launch'),
    ],
    restored_lessons,
)
relearned = teach_agent(second_goals, second_key, f'dm:{second_key}', 'Use a formal tone')
check(
    'restored: a revoked lesson still refuses to be learned again',
    agent_lessons.get(second_goals, relearned)['status'] == 'revoked',
)
check(
    'restored: presentation lesson',
    second_goals.presentation(SHOP_ROOT, second_key) == {'length': 'short'},
)
second_judges = agent_judge_store.JudgeStore(Path(SECOND_STATE) / agent_judge_store.STORE_NAME)
restored_profile = second_judges.profile(second_key)
check(
    'restored: judge profile',
    restored_profile['eagerness'] == 'high' and restored_profile['role_text'] == 'Sales helper',
)
check(
    'restored: judge offset',
    abs(second_judges.offsets(second_key, now=T0).get(f'dm:{second_key}', 0) - 0.1) < 1e-9,
)
check(
    'restored: the judge case lands in the new team',
    len(second_judges.cases(second_key, f'team:{second_team}')) == 1,
)

# Part 7: a restore happens only once per file.
with sqlite3.connect(str(policy.db_path())) as db:
    db.execute('DELETE FROM lessons WHERE bot_id=?', (second_bot,))
report = learned_mirror.sync_all()
check(
    'one-time restore: emptying the store does not pull the same file in again',
    not report.get('imported') and policy.list_lessons(second_bot) == [],
    report,
)
mirror_state = json_of(Path(SECOND_STATE) / learned_mirror.STATE_NAME)
check(
    'the restore is recorded in STATE_DIR',
    any(entry.get('imported') for entry in mirror_state['files'].values()),
)

# Part 8: forgetting, deleting and revoking all reach the mirror.
policy.forget(second_bot)
learned_mirror.sync_bot(second_bot, force=True)
check('forget: the private bot file is gone', not BOT_PRIVATE.exists())
shared = json_of(BOT_JSON)
check(
    'forget: the backed-up bot file keeps only what forget keeps',
    shared['lessons'] == []
    and shared['tuning'] == {}
    and [case['source'] for case in shared['cases']] == ['bootstrap'],
)
chatbot_store.delete_bot(second_bot)
check('deleting the bot removes both bot files', not BOT_JSON.exists() and not BOT_PRIVATE.exists())
bullets_id = next(
    lesson['id'] for lesson in second_lessons if lesson['text'] == 'Answer in short bullets'
)
agent_lessons.revoke(second_goals, bullets_id, by='owner')
learned_mirror.sync_all()
status_by_text = {lesson['text']: lesson['status'] for lesson in json_of(AGENT_JSON)['lessons']}
check(
    'a revoked agent lesson shows up in the next export',
    status_by_text.get('Answer in short bullets') == 'revoked',
)

# Part 9: the backup filter and the managed .gitignore keep private files out of git.
BACKUP_CASES = [
    (
        'backup skips Naota/learned/bots/x.private.json',
        'Shop/Naota/learned/bots/x.private.json',
        True,
    ),
    (
        'backup skips Naota/learned/agents/x.private.json',
        'Shop/Naota/learned/agents/x.private.json',
        True,
    ),
    ('backup keeps Naota/learned/bots/x.json', 'Shop/Naota/learned/bots/x.json', False),
    ('backup keeps a .private.json outside Naota/learned', 'Shop/notes/a.private.json', False),
]
for label, rel_path, skipped in BACKUP_CASES:
    check(label, git_brain._backup_skip(rel_path) is skipped)
check(
    'the managed .gitignore lists the private learned files',
    'Naota/learned/**/*.private.json' in git_brain._GITIGNORE,
)
if shutil.which('git'):
    repo = Path(tempfile.mkdtemp(prefix='naota-lm-git-'))
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    git_brain._ensure_gitignore_lines(str(repo))

    def git_ignores(rel_path):
        probe = subprocess.run(['git', '-C', str(repo), 'check-ignore', '-q', rel_path])
        return probe.returncode == 0

    check(
        'git ignores Naota/learned/bots/x.private.json',
        git_ignores('Naota/learned/bots/x.private.json'),
    )
    check('git tracks Naota/learned/bots/x.json', not git_ignores('Naota/learned/bots/x.json'))

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nall ok')
