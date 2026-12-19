"""claude.ai connectors alongside the long-lived Claude token.

    python tests/run.py claude_connectors_login     (no network, no real CLI)

The owner reported it that day, with a screenshot of Naota's own reply: after moving to the
long-lived token (`claude setup-token`), Claude Code stopped loading the connectors added on
claude.ai (Google Calendar, Gmail, Drive...). That is Claude Code's decision: a token passed in as
CLAUDE_CODE_OAUTH_TOKEN only carries scope `user:inference`, while claude.ai connectors need a
sign-in that holds `user:mcp_servers`.

What this pins:
  1. token mode runs on the machine's sign-in when it carries the connector scope, with the token
     kept as the backup;
  2. a sign-in lacking that scope, lacking a refresh token, or missing entirely: the token runs,
     as before;
  3. a turn that finds the sign-in dead hands over to the token (engine check plus router, once),
     and a fresh sign-in lifts that;
  4. the router does not mark the card signed out, reruns the same turn on the token, only once;
  5. the Models card reads which one runs; the ChatGPT browser sign-in asks for the connector
     scopes too.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-claude-conn-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import claude_auth  # noqa: E402
import config  # noqa: E402

failures = []
LONG_TOKEN = 'sk-ant-oat01-' + 'Ab3_x-' * 15 + 'Q9zK'
LOGIN_FILE = Path(tempfile.mkdtemp(prefix='naota-claude-cred-')) / '.credentials.json'
claude_auth.login_file = lambda: LOGIN_FILE
ON_TOKEN = {'CLAUDE_CODE_OAUTH_TOKEN': LONG_TOKEN}
FULL_SCOPES = ('user:inference', 'user:profile', 'user:mcp_servers')
EXPIRED_LOGIN_ERROR = (
    'Failed to authenticate: this login reached its time limit and '
    'cannot be renewed. Run claude auth login to sign in again'
)


def check(name, cond, more=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{more}]' if not cond and more else ''))
    if not cond:
        failures.append(name)


login_writes = [0]


def sign_in(scopes=FULL_SCOPES, refresh=True, exp=None):
    """Write a Claude Code login file; each call gets a newer mtime, even within one second."""
    oauth = {
        'accessToken': 'a',
        'expiresAt': exp or int(time.time() * 1000) + 3600_000,
        'scopes': list(scopes),
    }
    if refresh:
        oauth['refreshToken'] = 'r'
    LOGIN_FILE.write_text(json.dumps({'claudeAiOauth': oauth}), encoding='utf-8')
    stamp = time.time() + login_writes[0]
    login_writes[0] += 1
    os.utime(LOGIN_FILE, (stamp, stamp))


def forget_dead_login():
    claude_auth._LOGIN_DEAD.update(sig=None, at=0.0, claimed=False)


def token_mode():
    return {'model': {'claude_auth': 'token', 'claude_oauth_token': LONG_TOKEN}}


env_for = claude_auth.env_cho_cli

# --- 1-2. which credentials a `claude` process is given
forget_dead_login()
sign_in()
check(
    'CANARY: token mode with a connector-capable login runs on the login (claude.ai connectors load)',
    env_for(token_mode()) == {} and claude_auth.runs_on(token_mode()) == 'login',
)
check('the token stays saved as the backup', claude_auth.oauth_token(token_mode()) == LONG_TOKEN)
sign_in(scopes=('user:inference',))
check('a login without user:mcp_servers: the token runs', env_for(token_mode()) == ON_TOKEN)
sign_in(refresh=False)
check('a login with no refresh token: the token runs', env_for(token_mode()) == ON_TOKEN)
LOGIN_FILE.unlink()
check(
    'no login file (a Mac keeps it in the Keychain): the token runs, as before',
    env_for(token_mode()) == ON_TOKEN and claude_auth.runs_on(token_mode()) == 'token',
)
LOGIN_FILE.write_text('{broken', encoding='utf-8')
check('a broken login file: the token runs', env_for(token_mode()) == ON_TOKEN)
sign_in()
check('subscription mode is untouched', env_for({'model': {'claude_auth': 'subscription'}}) == {})
check(
    'API key mode is untouched',
    env_for({'model': {'claude_auth': 'api_key', 'anthropic_api_key': 'k'}})
    == {'ANTHROPIC_API_KEY': 'k'},
)
check(
    'token mode without a token saved: the login, as before',
    env_for({'model': {'claude_auth': 'token'}}) == {},
)
check(
    'never a token value read out of the login file',
    'accessToken' not in json.dumps(claude_auth._login_sig()),
)

# --- 3. the sign-in dies: the token takes over, and a new sign-in lifts it
config.write_settings({**config.read_settings(), 'model': token_mode()['model']})
forget_dead_login()
sign_in()
check(
    "the engine's own check hands over to the token (no claim yet)",
    claude_auth.note_login_failed(claim=False),
)
check('after it, turns run on the token', env_for() == ON_TOKEN)
check('the router claims that same refusal once', claude_auth.note_login_failed())
check(
    'CANARY: a second refusal (now on the token) is not taken over',
    not claude_auth.note_login_failed(),
)
check('token_took_over says the turn may run again on the token', claude_auth.token_took_over())
check(
    'token_took_over ends after its window', not claude_auth.token_took_over(now=time.time() + 600)
)
sign_in()
check(
    'CANARY: a new sign-in (the file changes) lifts the mark: the login runs again',
    not claude_auth.login_dead() and env_for() == {},
)
forget_dead_login()
sign_in(scopes=('user:inference',))
check(
    'a refusal while the token already ran is never taken over',
    not claude_auth.note_login_failed(claim=False) and not claude_auth.note_login_failed(),
)

import connect_health  # noqa: E402


def claude_light():
    return (connect_health._engines.get('claude') or {}).get('ok')


forget_dead_login()
sign_in()
connect_health._engines.pop('claude', None)
connect_health.flag_engine_auth_error('claude', EXPIRED_LOGIN_ERROR)
check(
    'CANARY: the engine light stays green when the token took over',
    claude_light() is not False and env_for() == ON_TOKEN,
)
forget_dead_login()
sign_in(scopes=('user:inference',))
connect_health.flag_engine_auth_error('claude', EXPIRED_LOGIN_ERROR)
check('a refused token still turns the light red', claude_light() is False)

# --- 4. the router
import main  # noqa: E402

CARD = 'anthropic-cli'
main.inbox.add = lambda *a, **k: None
main._SIGNED_OUT.clear()
forget_dead_login()
sign_in()
main._note_signin_lost(CARD)
check(
    'CANARY: the card is NOT marked signed out when the token takes over',
    not main._signed_out_until(CARD),
)
model_cfg = config.read_settings().get('model') or {}
first_route = main._chat_next_route(model_cfg, CARD, tried=[], reason='signin')
check(
    'the same turn runs again at once on Claude Code, now on the token',
    (first_route.get('route') or ('',))[0] == CARD and 'token' in first_route.get('status', ''),
    first_route,
)
check('the rerun uses the token', env_for() == ON_TOKEN)
main._note_signin_lost(CARD)
check(
    'CANARY: the token refused too: the card is marked as before',
    main._signed_out_until(CARD) > time.time(),
)
second_route = main._chat_next_route(model_cfg, CARD, tried=[CARD], reason='signin')
check(
    'and the turn is never sent back to the same card',
    (second_route.get('route') or ('',))[0] != CARD,
    second_route,
)
main._SIGNED_OUT.clear()
forget_dead_login()
sign_in()
main._note_signin_lost(CARD, account='acc-2')
check(
    "an extra account's refusal never touches account 1's login",
    not claude_auth.login_dead() and main._signed_out_until(CARD) > 0,
)
main._SIGNED_OUT.clear()

# --- 5. what the card reads, and the ChatGPT browser sign-in
forget_dead_login()
sign_in()
main_src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
check(
    'the status the card reads says which one runs',
    all(
        snippet in main_src
        for snippet in (
            'runs_on = claude_auth.runs_on()',
            'status["auth_runs_on"] = runs_on',
            'status["auth_connectors"]',
        )
    ),
)
console_js = (Path(ROOT) / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    'the card has a button that signs in for the connectors, on the existing login flow',
    'data-conn-login' in console_js
    and re.search(r"""['"]/claude/login-start['"]""", console_js)
    and re.search(r"""['"]/claude/login-poll['"]""", console_js),
)
CARD_KEYS = ('models.conn_on', 'models.conn_off', 'models.conn_btn', 'models.conn_s1')
LONG_DASHES = '\u2014\u2013'
for lang in ('vi', 'en'):
    words = json.loads(
        (Path(ROOT) / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8')
    )
    check(f"{lang}: the card's new lines are translated", all(words.get(key) for key in CARD_KEYS))
    check(
        f'{lang}: no em or en dash in them',
        not any(dash in words.get(key, '') for key in CARD_KEYS for dash in LONG_DASHES),
    )

import openai_oauth  # noqa: E402

query = parse_qs(urlparse(openai_oauth.start_browser()['authorize_url']).query)
scopes = (query.get('scope') or [''])[0].split()
CODEX_SCOPES = [
    'openid',
    'profile',
    'email',
    'offline_access',
    'api.connectors.read',
    'api.connectors.invoke',
]
check(
    'CANARY: the ChatGPT browser sign-in asks for the scopes Codex asks for (apps and connectors)',
    scopes == CODEX_SCOPES,
    scopes,
)

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    sys.exit(1)
print('All passed')
