"""Running Claude Code on the one-year token that `claude setup-token` prints.

    python tests/run.py claude_long_token     (offline; a stand-in `claude` plays setup-token inside a pseudo-terminal)

What the owner hit that day: the Claude Code sign-in "reached its time limit and
cannot be renewed", and every bot and job stopped with it. Anthropic's own fix
for unattended use is a token valid for a year, made by `claude setup-token` and
given to the CLI as CLAUDE_CODE_OAUTH_TOKEN. The Models card therefore offers a
third "Runs on" option: that token, obtained with one button (Naota runs the
command, shows the link, then takes the code the page displays) or pasted in.

Sections below:
  1. claude_auth: the `token` mode, the environment each `claude` receives, how a
     token is recognised and how its year is counted;
  2. the token is a secret: encrypted on disk and absent from /settings;
  3. saving, removing, and the card's Disconnect (which forgets it too);
  4. an extra Claude account never borrows account 1's token;
  5. `claude auth status` runs with the token, and the engine light accounts for
     it (red once expired, a reminder a week before);
  6. claude_setup_token driven against a stand-in `claude`: the link, the code,
     catching the token even when it wraps, and a refused code.
"""

import _paths  # noqa: F401
import asyncio
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-long-token-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import claude_auth  # noqa: E402
import claude_setup_token  # noqa: E402
import config as cfgmod  # noqa: E402

# If this machine had a login that can use connectors, claude_auth.login_first
# would prefer it. Everything here is about the token alone, so point the login
# file at an empty folder.
claude_auth.login_file = (
    lambda: Path(tempfile.mkdtemp(prefix='naota-no-login-')) / '.credentials.json'
)

_failed_names = []
TOKEN = 'sk-ant-oat01-' + 'Ab3_x-' * 15 + 'Q9zK'
DAY = 86400


def check(name, cond, extra='') -> None:
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond and extra else ''))
    if not cond:
        _failed_names.append(name)


def with_model(**fields):
    """A settings dict carrying only the given model fields."""
    return {'model': dict(fields)}


def update_model(**fields):
    """Write the given model fields into the real settings file and return the settings."""
    settings = cfgmod.read_settings()
    settings['model'].update(fields)
    cfgmod.write_settings(settings)
    return settings


def saved_model():
    return cfgmod.read_settings()['model']


# Section 1: claude_auth helpers.
env_cases = [
    (
        'CANARY: token mode hands the token to `claude` as CLAUDE_CODE_OAUTH_TOKEN',
        with_model(claude_auth='token', claude_oauth_token=TOKEN),
        {'CLAUDE_CODE_OAUTH_TOKEN': TOKEN},
    ),
    (
        "token mode with no token falls back to the machine's own sign-in",
        with_model(claude_auth='token'),
        {},
    ),
    (
        'the signed-in plan passes nothing, even with a token saved',
        with_model(claude_auth='subscription', claude_oauth_token=TOKEN),
        {},
    ),
    (
        'API key mode still passes the key',
        with_model(claude_auth='api_key', anthropic_api_key='sk-ant-api03-x'),
        {'ANTHROPIC_API_KEY': 'sk-ant-api03-x'},
    ),
]
for label, settings, expected_env in env_cases:
    check(label, claude_auth.env_cho_cli(settings) == expected_env)

check(
    'an unknown mode is the signed-in plan',
    claude_auth.che_do(with_model(claude_auth='weird')) == 'subscription',
)
check(
    'a token runs the plan (on_plan), an API key does not',
    claude_auth.on_plan(with_model(claude_auth='token', claude_oauth_token=TOKEN))
    and not claude_auth.on_plan(with_model(claude_auth='api_key', anthropic_api_key='k')),
)
pasted_messily = '  ' + TOKEN[:40] + '\n' + TOKEN[40:] + ' '
check(
    'a setup-token is recognised, pasted with stray spaces and a line break',
    claude_auth.valid_token(pasted_messily),
)
not_tokens = ['sk-ant-api03-' + 'a' * 40, 'abc#def', 'sk-ant-oat01-short']
check(
    'an API key or a login code is not a token',
    not any(claude_auth.valid_token(candidate) for candidate in not_tokens),
)

now = time.time()
fresh_info = claude_auth.token_info(
    with_model(claude_oauth_token=TOKEN, claude_oauth_token_at=now - 10 * DAY), now=now
)
check(
    "the token's year counts from the day it was saved",
    fresh_info.get('set')
    and fresh_info.get('tail') == 'Q9zK'
    and fresh_info.get('days_left') == 355
    and not fresh_info.get('expired'),
    fresh_info,
)
check('never the token itself in what the card reads', TOKEN not in json.dumps(fresh_info))
stale_info = claude_auth.token_info(
    with_model(claude_oauth_token=TOKEN, claude_oauth_token_at=now - 366 * DAY), now=now
)
check('a token past its year is expired', stale_info.get('expired') is True, stale_info)

# Sections 2 and 3: storage, /settings, and the save / remove / disconnect paths.
import main  # noqa: E402

update_model(claude_oauth_token=TOKEN)
if hasattr(cfgmod, 'SETTINGS_PATH'):
    settings_file = Path(cfgmod.SETTINGS_PATH)
else:
    settings_file = Path(cfgmod.STATE_DIR) / 'settings.json'
file_text = settings_file.read_text(encoding='utf-8') if settings_file.exists() else ''
check(
    'CANARY: the token is encrypted on disk',
    bool(file_text) and TOKEN not in file_text,
    str(settings_file),
)
check('and reads back as is', saved_model()['claude_oauth_token'] == TOKEN)
settings_view = main.settings_get()
check(
    'CANARY: /settings never carries the token',
    TOKEN not in json.dumps(settings_view, ensure_ascii=False),
)
claude_card = next(
    provider
    for provider in settings_view['model']['providers']
    if provider['id'] == 'anthropic-cli'
)
check(
    'the Claude card gets its dates and last 4 characters',
    (claude_card.get('auth_token') or {}).get('tail') == 'Q9zK',
    claude_card.get('auth_token'),
)
update_model(claude_oauth_token='')

side_effects = []
original_probe_engines = main.connect_health.probe_engines
original_engine_reconnected = main.connect_health.engine_reconnected
main.warm_pool.POOL.drop_kind = lambda kind: side_effects.append(('drop', kind))
main.connect_health.engine_reconnected = lambda name: side_effects.append(('reconnected', name))
main.connect_health.probe_engines = lambda: side_effects.append(('probe',))
main._SIGNED_OUT['anthropic-cli'] = time.time() + 600

refused = main._claude_token_save('sk-ant-api03-' + 'a' * 40)
check(
    'an API key pasted as a token is refused with a sentence',
    refused.get('ok') is False and 'sk-ant-oat01-' in refused['error'],
)
save_reply = main._claude_token_save(' ' + TOKEN + '\n')
model = saved_model()
check(
    'CANARY: saving switches Claude Code to the token',
    save_reply.get('ok')
    and model['claude_auth'] == 'token'
    and model['claude_oauth_token'] == TOKEN
    and model['claude_oauth_token_at'] > 0,
    save_reply,
)
check(
    'the answer names the token without showing it',
    TOKEN not in json.dumps(save_reply) and save_reply['token']['tail'] == 'Q9zK',
)
check(
    'warm `claude` processes are dropped and the light goes green',
    ('drop', 'claude') in side_effects and ('reconnected', 'claude') in side_effects,
    side_effects,
)
check(
    'the signed-out mark of the card is lifted at once',
    not main._signed_out_until('anthropic-cli'),
)
check(
    'every `claude` now runs on it',
    claude_auth.env_cho_cli() == {'CLAUDE_CODE_OAUTH_TOKEN': TOKEN},
)

remove_reply = main.claude_token_remove()
model = saved_model()
check(
    'removing forgets it and goes back to the signed-in plan',
    remove_reply.get('removed') is True
    and not model['claude_oauth_token']
    and model['claude_auth'] == 'subscription',
    (remove_reply, model['claude_auth']),
)

main._claude_token_save(TOKEN)
main.claude_auth_logout = lambda: {'ok': True}
main.claude_logout()
model = saved_model()
check(
    'CANARY: Disconnect on the card also forgets the token',
    not model['claude_oauth_token'] and model['claude_auth'] == 'subscription',
)

# Section 4: a second Claude account must not inherit account 1's token.
import plan_accounts  # noqa: E402


class EngineWithTokenEnv:
    def _options(self):
        return SimpleNamespace(env={'PATH': '/bin', 'CLAUDE_CODE_OAUTH_TOKEN': TOKEN})


second_account = EngineWithTokenEnv()
plan_accounts._claude_use(second_account, '/tmp/acc2')
second_env = second_account._options().env
check(
    "CANARY: an extra account runs on its own folder, without account 1's token",
    second_env.get('CLAUDE_CONFIG_DIR') == '/tmp/acc2'
    and 'CLAUDE_CODE_OAUTH_TOKEN' not in second_env,
    second_env,
)
first_account = EngineWithTokenEnv()
plan_accounts._claude_use(first_account, None)
check(
    'account 1 keeps it',
    first_account._options().env.get('CLAUDE_CODE_OAUTH_TOKEN') == TOKEN,
)

# Section 5: `claude auth status` and the engine light.
import claude_cli  # noqa: E402
import connect_health  # noqa: E402

connect_health.probe_engines = original_probe_engines
connect_health.engine_reconnected = original_engine_reconnected

status_call = {}
original_subprocess_run = claude_cli.subprocess.run


def answer_auth_status(args, **kw):
    status_call['env'] = kw.get('env')
    return SimpleNamespace(
        stdout=json.dumps({'loggedIn': True, 'authMethod': 'oauth_token'}), returncode=0
    )


claude_cli.find_claude_cli = lambda: '/usr/bin/claude'
claude_cli.subprocess.run = answer_auth_status
update_model(claude_auth='token', claude_oauth_token=TOKEN, claude_oauth_token_at=int(time.time()))
claude_cli.auth_quen_cache()
status = claude_cli.auth_status(bo_qua_cache=True)
claude_cli.subprocess.run = original_subprocess_run
check(
    'CANARY: `claude auth status` is asked with the token',
    (status_call.get('env') or {}).get('CLAUDE_CODE_OAUTH_TOKEN') == TOKEN,
)
check(
    'and a token is a sign-in method, not a plan name',
    status.get('connected')
    and status.get('plan') == ''
    and status.get('auth_method') == 'oauth_token',
    status,
)

connect_health.engines_in_use = lambda: {'claude'}
connect_health.probe_claude_credentials = lambda path=None: (
    False,
    'Chưa đăng nhập Claude Code trên máy này.',
)
connect_health.on_engine_down = None


def claude_light():
    return connect_health._engines.get('claude') or {}


def token_saved_days_ago(days):
    return update_model(claude_oauth_token_at=int(time.time()) - days * DAY)


connect_health._engines.clear()
connect_health.probe_engines()
check(
    'CANARY: the light is green on a token, whatever the login file says',
    claude_light().get('ok') is True,
    connect_health._engines.get('claude'),
)
token_saved_days_ago(400)
connect_health._engines.clear()
connect_health.probe_engines()
light = claude_light()
check(
    'an expired token turns it red with a sentence',
    light.get('ok') is False and 'hết hạn' in light.get('message', ''),
    light,
)

# The card shows no countdown. Instead, one week before the year runs out, the
# bell tells the owner what to do.
reminders = []
connect_health.on_claude_token_soon = lambda info: reminders.append(info)
settings = token_saved_days_ago(300)
connect_health._engines.clear()
connect_health.probe_engines()
check('months before the end: no reminder', reminders == [])
settings['model']['claude_oauth_token_at'] = int(time.time()) - 360 * DAY
cfgmod.write_settings(settings)
connect_health.probe_engines()
check(
    'CANARY: a week before the end the owner is reminded, and the light stays green',
    len(reminders) == 1
    and reminders[0].get('days_left', 99) <= 7
    and claude_light().get('ok') is True,
    reminders,
)
bell_notices = []
main.inbox.add = lambda text, **kw: bell_notices.append((text, kw))
main._claude_token_soon(reminders[0] if reminders else {'expires_at': int(time.time()) + 5 * DAY})
check(
    'the reminder is one bell notice a day naming the step',
    len(bell_notices) == 1
    and bell_notices[0][1].get('dedup', '').startswith('claude-token-soon:')
    and 'Models' in bell_notices[0][0],
    bell_notices,
)

# Section 6: claude_setup_token against a stand-in `claude`. The script mimics
# the real terminal output: escape codes, an OSC 8 hyperlink for the link, and
# the token printed whole, wrapped over two lines (FAKE_MODE=wrap), or refused.
STAND_IN_SCRIPT = r"""#!/usr/bin/env python3
import os, sys, time
mode = os.environ.get("FAKE_MODE", "ok")
if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
    print("token leaked into setup-token"); sys.exit(3)
url = "https://claude.ai/oauth/authorize?ABCdef123"
sys.stdout.write("\x1b[2J\x1b[HWelcome to Claude Code\r\n Opening browser to sign in...\r\n")
sys.stdout.write("Browser didn't open? Use the url below to sign in\r\n")
sys.stdout.write("\x1b]8;;" + url + "\x07" + url[:30] + "\x1b]8;;\x07\r\n Paste code here if prompted > ")
sys.stdout.flush()
code = sys.stdin.readline().strip()
if mode == "bad" or code != "good#state":
    sys.stdout.write("\r\n\x1b[31m✘ OAuth error: That code wasn't accepted. Press Enter to retry\x1b[0m\r\n")
    sys.stdout.flush(); time.sleep(30); sys.exit(1)
tok = "sk-ant-oat01-" + "Zy9_q-" * 15 + "W1nE"
half = len(tok) // 2
sys.stdout.write("\r\n✓ Long-lived authentication token created successfully!\r\n\r\nYour OAuth token (valid for 1 year):\r\n\r\n")
sys.stdout.write(("\x1b[1m" + tok[:half] + "\r\n" + tok[half:] + "\x1b[0m") if mode == "wrap" else tok)
sys.stdout.write("\r\n\r\nStore this token securely.\r\n")
sys.stdout.flush(); time.sleep(0.3)
"""
PRINTED_TOKEN = 'sk-ant-oat01-' + 'Zy9_q-' * 15 + 'W1nE'
stand_in_cli = Path(tempfile.mkdtemp(prefix='fake-claude-')) / 'claude'
stand_in_cli.write_text(STAND_IN_SCRIPT, encoding='utf-8')
stand_in_cli.chmod(stand_in_cli.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

if not claude_setup_token.supported():
    print('skip setup-token checks: no pseudo-terminal on this machine')
else:
    # A token in the server's own environment must never reach setup-token.
    os.environ['CLAUDE_CODE_OAUTH_TOKEN'] = 'sk-ant-oat01-server-wide'
    start_reply = claude_setup_token.start(str(stand_in_cli))
    check(
        'CANARY: the sign-in link comes back, whole, from the terminal hyperlink',
        start_reply.get('ok')
        and start_reply.get('url') == 'https://claude.ai/oauth/authorize?ABCdef123',
        start_reply,
    )
    check('waiting for the code', claude_setup_token.poll() == {'waiting': True})
    code_reply = claude_setup_token.send_code('  good#state \n')
    check(
        'CANARY: the pasted code is typed in and the printed token is caught',
        code_reply.get('ok') and code_reply.get('token') == PRINTED_TOKEN,
        code_reply,
    )
    check(
        'take_token hands it over once and forgets it',
        claude_setup_token.take_token() == PRINTED_TOKEN
        and claude_setup_token.poll() == {'waiting': False},
    )

    os.environ['FAKE_MODE'] = 'wrap'
    claude_setup_token.start(str(stand_in_cli))
    code_reply = claude_setup_token.send_code('good#state')
    check(
        'a token wrapped over two lines is still caught whole',
        code_reply.get('token') == PRINTED_TOKEN,
        code_reply,
    )
    claude_setup_token.stop()

    os.environ['FAKE_MODE'] = 'bad'
    claude_setup_token.start(str(stand_in_cli))
    code_reply = claude_setup_token.send_code('wrong')
    error_text = code_reply.get('error', '')
    check(
        "a refused code says so, without the terminal's 'Press Enter' and its symbol",
        code_reply.get('ok') is False
        and "wasn't accepted" in error_text
        and 'Press Enter' not in code_reply['error']
        and '✘' not in code_reply['error'],
        code_reply,
    )
    claude_setup_token.stop()
    os.environ.pop('FAKE_MODE', None)
    os.environ.pop('CLAUDE_CODE_OAUTH_TOKEN', None)

    check(
        'a code before any start is refused politely',
        claude_setup_token.send_code('x').get('ok') is False,
    )

    claude_setup_token.start(str(stand_in_cli))
    card_reply = main.claude_token_code('good#state')
    model = saved_model()
    check(
        "CANARY: the card's code saves the token and switches Claude Code to it",
        card_reply.get('ok')
        and model['claude_oauth_token'] == PRINTED_TOKEN
        and model['claude_auth'] == 'token'
        and PRINTED_TOKEN not in json.dumps(card_reply),
        card_reply,
    )

# find_token must wait for the blank line that ends the token, so a token cut
# across two reads of the terminal is never taken half-way.
first_half = PRINTED_TOKEN[:40]
second_half = PRINTED_TOKEN[40:]
find = claude_setup_token.find_token
check(
    'CANARY: half a token at the end of a piece of output is never taken',
    find('Your token:\r\n' + first_half) == ''
    and find('Your token:\r\n' + PRINTED_TOKEN + '\r\n') == ''
    and find('Your token:\r\n' + PRINTED_TOKEN + '\r\n\r\n') == PRINTED_TOKEN
    and find('Your token:\r\r\n' + first_half + '\r\r\n' + second_half + '\r\r\n\r\r\n')
    == PRINTED_TOKEN,
)
check(
    'a line after the token that is a sentence is not glued on',
    find(PRINTED_TOKEN + '\r\nStore this token securely.\r\n') == PRINTED_TOKEN,
)
check(
    'the last line counts once the command has exited',
    find(PRINTED_TOKEN, final=True) == PRINTED_TOKEN,
)
check(
    'the terminal helpers strip every escape',
    claude_setup_token.plain('\x1b[1mA\x1b[0m\x1b]8;;http://x\x07B\x1b]8;;\x07') == 'AB',
)

print()
if _failed_names:
    print(f'FAILED {len(_failed_names)}: {_failed_names}')
    sys.exit(1)
print('All passed')
