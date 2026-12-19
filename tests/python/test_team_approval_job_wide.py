"""An owner's yes to a plain read in one step of a team job covers the rest of that job.

    python tests/run.py team_approval_job_wide      (no network)

Background: the owner approved a WebFetch of a public docs page, then the rerun fetched the same
page from a different member's step and the gate raised a second card for it. Plain reads are now
approved per job. Anything that writes, sends, publishes or orders is still tied to the step it
was approved for and may be used only once.

What is covered:
  1. job_wide_read is true only for a native WebFetch of an ordinary http(s) address; action
     words in the address, hub tools, shell commands and file writes are all excluded.
  2. A WebFetch fingerprint keeps the address alone, so two prompts about one page match.
  3. Other steps of the same job reuse an approved read, also after it has been used.
  4. Other jobs, the same job id under another team, and a revoked request get no reuse.
  5. A write approved for one step is not reused by a sibling step, nor twice in its own step.
  6. The dashboard view flags which actions were approved for the whole job.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-job-wide-')
STATE = Path(os.environ['NAOTA_STATE_DIR'])

import team_approval  # noqa: E402
import team_gate  # noqa: E402

failed_names = []


def check(name, cond, extra=''):
    note = f'  [{extra}]' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{note}")
    if not cond:
        failed_names.append(name)


DOCS = 'https://docs.example.com/guide/install'


def fetch(url):
    return {'url': url}


# Part 1: what job_wide_read accepts. Each row: label, call kind, tool, arguments, expected.
JOB_WIDE_CASES = [
    ('a WebFetch of a public page is a job-wide read', 'native', 'WebFetch', fetch(DOCS), True),
    (
        'a query string alone does not stop it',
        'native',
        'WebFetch',
        fetch(DOCS + '?lang=vi&page=2'),
        True,
    ),
    (
        'a bot sendMessage address is not',
        'native',
        'WebFetch',
        fetch('https://api.telegram.org/bot123:abc/sendMessage?chat_id=1&text=hi'),
        False,
    ),
    (
        'an address with a delete link is not',
        'native',
        'WebFetch',
        fetch('https://shop.example.com/x/delete?id=3'),
        False,
    ),
    (
        'an address carrying a key is not',
        'native',
        'WebFetch',
        fetch('https://x.example.com/a?api_key=1'),
        False,
    ),
    (
        'user info in the host is not',
        'native',
        'WebFetch',
        fetch('https://u:p@x.example.com/a'),
        False,
    ),
    ('a non-http scheme is not', 'native', 'WebFetch', fetch('file:///etc/passwd'), False),
    ('a hub tool is not', 'hub', 'zalo_send_message', {'text': 'hi'}, False),
    # Added in review: encoded action words, GET-triggered endpoints (Apps Script, ntfy) and
    # query keys that carry an action.
    (
        'a percent-encoded bot sendMessage is not',
        'native',
        'WebFetch',
        fetch('https://api.telegram.org/%62ot1:AA/%73endMessage?chat_id=1&text=hi'),
        False,
    ),
    (
        'a double-encoded action word is not',
        'native',
        'WebFetch',
        fetch('https://x.example.com/%2573end'),
        False,
    ),
    (
        'an Apps Script /exec is not',
        'native',
        'WebFetch',
        fetch('https://script.google.com/macros/s/ID/exec?row=1'),
        False,
    ),
    (
        'an ntfy publish by GET is not',
        'native',
        'WebFetch',
        fetch('https://ntfy.sh/alerts/trigger?message=hi'),
        False,
    ),
    (
        'an api run endpoint is not',
        'native',
        'WebFetch',
        fetch('https://x.example.com/api/v1/run?job=deploy'),
        False,
    ),
    (
        'a query key outside paging, search and display is not',
        'native',
        'WebFetch',
        fetch('https://x.example.com/docs?message=x'),
        False,
    ),
    (
        'a search page is',
        'native',
        'WebFetch',
        fetch('https://x.example.com/search?q=xin+chao'),
        True,
    ),
    (
        'an API reference page is',
        'native',
        'WebFetch',
        fetch('https://docs.example.com/api/reference?lang=en'),
        True,
    ),
    (
        'a shell command is not',
        'native',
        'Bash',
        {'command': 'curl https://docs.example.com'},
        False,
    ),
    ('a file write is not', 'native', 'Write', {'file_path': '/tmp/a'}, False),
]
for label, kind, tool, args, expected in JOB_WIDE_CASES:
    verdict = bool(team_gate.job_wide_read(kind, tool, args))
    check(label, verdict is expected)

# Part 2: the fingerprint of a WebFetch ignores its prompt.
first_args = team_gate._native_args('WebFetch', {'url': DOCS, 'prompt': 'How do I install it?'})
second_args = team_gate._native_args('WebFetch', {'url': DOCS, 'prompt': 'List the requirements'})
check(
    'WebFetch arguments keep only the address',
    first_args == {'url': DOCS} and first_args == second_args,
    (first_args, second_args),
)

store = team_approval.ApprovalStore(STATE / 'team.sqlite3')
decision_counter = iter(range(10**6))


def approve(team, task, step, calls):
    """Open a card for `calls` [(kind, name, args)] on `step`, approve it, grant it to the step."""
    fingerprints = []
    for kind, name, args in calls:
        fingerprints.append(
            {
                'fp': team_approval.fingerprint(kind, name, args),
                'label': name,
                'call': f'{name} {args}',
                'job_wide': team_gate.job_wide_read(kind, name, args),
            }
        )
    card = store.create(
        team_id=team,
        task_id=task,
        step_id=step,
        team_rev=1,
        requested_by='agent',
        kind='action',
        title='t',
        action='a',
        fingerprints=fingerprints,
    )
    key = f'k{next(decision_counter)}'
    outcome = store.decide(card['approval_id'], 'approve', by='owner', decision_key=key)
    store.granted_step(card['approval_id'], step)
    return card['approval_id'], outcome


def gate_allows(team, task, step, kind, name, args):
    """Open a gate for the step, ask it about one call, and always close it again."""
    gate = team_gate.open_gate(store, team, task, step)
    try:
        allowed, _ = team_gate.decide(gate, kind, name, args, name)
        return allowed
    finally:
        team_gate.close_gate(gate.gate_id)


def try_native(team, task, step, tool, tool_input):
    gate = team_gate.open_gate(store, team, task, step)
    try:
        args = team_gate._native_args(tool, tool_input)
        allowed, _ = team_gate.decide(gate, 'native', tool, args, tool)
        return allowed
    finally:
        team_gate.close_gate(gate.gate_id)


def try_hub(team, task, step, name, args):
    return gate_allows(team, task, step, 'hub', name, args)


# Part 3: a read approved in one step serves every step of its job.
docs_card, docs_outcome = approve('tm1', 'job1', 'step-a', [('native', 'WebFetch', fetch(DOCS))])
check("the owner's approval went through", docs_outcome.get('ok'), docs_outcome)
check(
    'the step it was granted to fetches the page',
    try_native('tm1', 'job1', 'step-a', 'WebFetch', {'url': DOCS, 'prompt': 'first question'}),
)
check(
    "another member's step of the same job fetches it without a new card",
    try_native('tm1', 'job1', 'step-b', 'WebFetch', {'url': DOCS, 'prompt': 'another question'}),
)
check(
    'and again later in the same job',
    try_native('tm1', 'job1', 'step-c', 'WebFetch', fetch(DOCS)),
)
card_view = team_approval.view(store.get(docs_card))
view_flags = [action.get('job_wide') for action in card_view['actions']]
check('the view marks it as approved for the whole job', view_flags == [True])
reuse_events = [event for event in store.events(docs_card) if event.get('kind') == 'reused']
check('each reuse is recorded', len(reuse_events) == 2)
for extra_step in range(team_approval.JOB_WIDE_MAX_REUSES - 2):
    try_native('tm1', 'job1', f'step-r{extra_step}', 'WebFetch', fetch(DOCS))
check(
    'reuse stops at the cap, so one approval cannot fetch the address without end',
    not try_native('tm1', 'job1', 'step-over', 'WebFetch', fetch(DOCS)),
)

# Part 4: the approval never leaks out of its job.
check(
    'another job of the same team is stopped',
    not try_native('tm1', 'job2', 'step-x', 'WebFetch', fetch(DOCS)),
)
check(
    'the same job id in another team is stopped',
    not try_native('tm2', 'job1', 'step-x', 'WebFetch', fetch(DOCS)),
)
check(
    'a different page in the same job is stopped',
    not try_native('tm1', 'job1', 'step-b', 'WebFetch', fetch('https://docs.example.com/other')),
)
approve('tm1', 'job3', 'step-a', [('native', 'WebFetch', fetch(DOCS))])
store.close_task('job3', 'revoked', 'owner revoked', from_statuses=('approved', 'consumed'))
check(
    'after the request was revoked the read is stopped again',
    not try_native('tm1', 'job3', 'step-b', 'WebFetch', fetch(DOCS)),
)

# Part 5: real actions remain one step, one use.
GREETING = {'thread': '1', 'text': 'hello'}
approve('tm1', 'job4', 'step-a', [('hub', 'zalo_send_message', GREETING)])
check(
    'the approved send runs once in its step',
    try_hub('tm1', 'job4', 'step-a', 'zalo_send_message', GREETING),
)
check(
    'not a second time in its step',
    not try_hub('tm1', 'job4', 'step-a', 'zalo_send_message', GREETING),
)
check(
    'not in another step of the same job',
    not try_hub('tm1', 'job4', 'step-b', 'zalo_send_message', GREETING),
)
BOT_SEND = fetch('https://api.telegram.org/bot1:x/sendMessage?chat_id=1&text=hi')
approve('tm1', 'job5', 'step-a', [('native', 'WebFetch', BOT_SEND)])
first_use = try_native('tm1', 'job5', 'step-a', 'WebFetch', BOT_SEND)
check(
    'a fetch that may act is approved for its step only',
    first_use
    and not try_native('tm1', 'job5', 'step-b', 'WebFetch', BOT_SEND)
    and not try_native('tm1', 'job5', 'step-a', 'WebFetch', BOT_SEND),
)

print()
if failed_names:
    print(f'{len(failed_names)} FAILED')
    raise SystemExit(1)
print('all ok')
