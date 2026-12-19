"""Chatbot and channel-account filters match every spelling of one brain.

    python tests/run.py brain_filter_spellings      (no network)

A bot saved with the brain "/brains/Brain Default" vanished from the Chatbot page, because the
dashboard asks with the short alias "brain" while the filter compared the strings directly. These
checks pin the fix: "brain", "path:<dir>", the absolute path and a trailing slash all name the same
brain, while an unknown or different brain is never folded into Brain Default."""

from _paths import ROOT, SERVER  # noqa: F401
import os
import tempfile
from pathlib import Path

_STATE_DIR = tempfile.mkdtemp(prefix='naota-brain-filter-')
os.environ['NAOTA_STATE_DIR'] = _STATE_DIR
os.environ['BRAINS_DIR'] = str(Path(_STATE_DIR) / 'brains')
os.environ['NAOTA_SESSIONS_DB'] = str(Path(_STATE_DIR) / 'sessions.db')

import main  # noqa: E402
import brain_ident  # noqa: E402
import channel_accounts  # noqa: E402
import chatbot_store  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_failures = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


DEFAULT_DIR = str(main._default_brain_dir())
OTHER_DIR = Path(_STATE_DIR) / 'brains' / 'Shop'
OTHER_DIR.mkdir(parents=True, exist_ok=True)
GONE_DIR = str(Path(_STATE_DIR) / 'brains' / 'Deleted')


# Part 1: the helper itself. The default brain can be written as the alias, an absolute path, a
# path: prefix, or with a trailing slash; all are one brain, while a missing path must not be folded
# into the default.
record('alias and absolute path are the same brain', brain_ident.same_brain('brain', DEFAULT_DIR))
record('path: prefix is understood', brain_ident.same_brain(f'path:{DEFAULT_DIR}', 'brain'))
record('trailing slash is the same brain', brain_ident.same_brain(DEFAULT_DIR + '/', 'brain'))
record('another brain is not the default', not brain_ident.same_brain(str(OTHER_DIR), 'brain'))
record(
    'a missing path is not folded into the default', not brain_ident.same_brain(GONE_DIR, 'brain')
)
record(
    'empty never matches',
    not brain_ident.same_brain('', 'brain') and not brain_ident.same_brain('', ''),
)
record('main uses the same default brain', brain_ident.default_dir() == main._default_brain_dir())


# Part 2: channel accounts filtered by brain.
acct_abs, _ = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '1:a', 'external_id': 'abs_bot', 'brain': DEFAULT_DIR}
)
acct_alias, _ = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '2:b', 'external_id': 'alias_bot', 'brain': 'brain'}
)
acct_other, _ = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '3:c', 'external_id': 'other_bot', 'brain': str(OTHER_DIR)}
)
a_free, _ = channel_accounts.create_account(
    {'channel': 'telegram', 'token': '4:d', 'external_id': 'free_bot'}
)
visible_ids = {account['id'] for account in channel_accounts.list_accounts(brain='brain')}
record("account saved with the absolute path shows under 'brain'", acct_abs in visible_ids)
record("account saved with the alias shows under 'brain'", acct_alias in visible_ids)
record('unassigned account still shows everywhere', a_free in visible_ids)
record("another brain's account stays hidden", acct_other not in visible_ids)
visible_ids = {account['id'] for account in channel_accounts.list_accounts(brain=str(OTHER_DIR))}
record(
    "other brain sees its own account, not the default's",
    acct_other in visible_ids and acct_abs not in visible_ids and acct_alias not in visible_ids,
)


# Part 3: GET /chatbots?brain=... through the real endpoint.
first_bot, create_err = chatbot_store.create_bot(
    {'name': 'Shop bot', 'agent_slug': 'cskh', 'brain': DEFAULT_DIR, 'account_ids': [acct_abs]}
)
record('bot created with an absolute brain path', bool(first_bot) and not create_err)
second_bot, create_err = chatbot_store.create_bot(
    {
        'name': 'Other bot',
        'agent_slug': 'cskh',
        'brain': str(OTHER_DIR),
        'account_ids': [acct_other],
    }
)
record('bot created in another brain', bool(second_bot) and not create_err)

app = FastAPI()
app.get('/chatbots')(main.chatbots_list)
client = TestClient(app)


def bots_for(brain):
    response = client.get('/chatbots', params={'brain': brain})
    return (
        {bot['id'] for bot in response.json().get('bots', [])}
        if response.status_code == 200
        else None
    )


listed = bots_for('brain')
record(
    '/chatbots?brain=brain returns the bot saved with the absolute path',
    listed is not None and first_bot in listed,
)
record(
    "/chatbots?brain=brain hides the other brain's bot",
    listed is not None and second_bot not in listed,
)
listed = bots_for(DEFAULT_DIR)
record(
    '/chatbots with the absolute path returns the same bot',
    listed is not None and first_bot in listed,
)
listed = bots_for(str(OTHER_DIR))
record('/chatbots for the other brain returns only its bot', listed == {second_bot})
listed = bots_for(GONE_DIR)
record('/chatbots for a missing brain returns nothing', listed == set())
listed = bots_for('')
record(
    '/chatbots with no filter returns every bot',
    listed is not None and {first_bot, second_bot} <= listed,
)


# Part 4: the agent-delete guard sees bots whichever way the agent's brain was written. Both bots
# point at agent "cskh" of the default brain (stored there as the alias "brain").
record(
    'bots_using_agent matches the alias against an absolute path',
    {bot['id'] for bot in chatbot_store.bots_using_agent(DEFAULT_DIR, 'cskh')}
    == {first_bot, second_bot},
)
record(
    'bots_using_agent does not match another brain',
    chatbot_store.bots_using_agent(str(OTHER_DIR), 'cskh') == [],
)

if _failures:
    print(f'\n{len(_failures)} FAIL')
    raise SystemExit(1)
print('\nAll passed')
