"""Owner chats on the Claude Code engine get the Claude in Chrome tools.

In print mode, which is what the Agent SDK uses, Claude Code ignores its own
"Enabled by default" Chrome setting and only adds the browser tools when given
`--chrome`. Naota passes that flag on owner chat turns when the setting is on and
the installed CLI supports the flag. Customer bots and gated background runs
never get it.

    python tests/run.py claude_chrome
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-chrome-'))
import claude_cli  # noqa: E402
import main as srv  # noqa: E402

fails = []


def check(name, cond, extra='') -> None:
    note = ('  [' + str(extra) + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


claude_config_dir = tempfile.mkdtemp(prefix='naota-claude-cfg-')
os.environ['CLAUDE_CONFIG_DIR'] = claude_config_dir
cli_flags = {'chrome_supported': True}
claude_cli.co_co = lambda co: cli_flags['chrome_supported'] if co == '--chrome' else False


def write_claude_json(content) -> None:
    """Write ~/.claude.json; a str is written as is so broken JSON can be tested."""
    with open(os.path.join(claude_config_dir, '.claude.json'), 'w', encoding='utf-8') as handle:
        handle.write(content if isinstance(content, str) else json.dumps(content))


def extra_args(engine):
    return getattr(engine._options(), 'extra_args', None) or {}


# Reading Claude Code's own "Enabled by default" setting.
try:
    import claude_chrome
except ImportError:
    claude_chrome = None
default_on = getattr(claude_chrome, 'default_on', None)
check('claude_chrome.default_on exists', callable(default_on))
if callable(default_on):
    check('no .claude.json: off', default_on() is False)
    write_claude_json({'claudeInChromeDefaultEnabled': True})
    check('Enabled by default on + CLI knows --chrome: on', default_on() is True)
    cli_flags['chrome_supported'] = False
    check(
        'an old CLI without --chrome: off, so the turn never dies on an unknown option',
        default_on() is False,
    )
    cli_flags['chrome_supported'] = True
    for content, label in (
        ({'claudeInChromeDefaultEnabled': False}, 'Enabled by default off: off'),
        ('{broken', 'unreadable .claude.json: off'),
        ([1], '.claude.json that is not an object: off'),
    ):
        write_claude_json(content)
        check(label, default_on() is False)

write_claude_json({'claudeInChromeDefaultEnabled': True})


class EngineWithChromeSwitch:
    chrome = False


cli_chrome = getattr(srv, '_cli_chrome', None)
check('main._cli_chrome exists', callable(cli_chrome))
if callable(cli_chrome):
    engine = EngineWithChromeSwitch()
    cli_chrome(engine)
    check('owner chat turn: chrome on', engine.chrome is True)
    cli_chrome(engine, owner=False)
    check(
        'customer bot turn on the same engine object: chrome switched back off',
        engine.chrome is False,
    )

# Every engine Naota builds (claude_cli.claude_engine) adds --chrome beside the
# system prompt file, and never on a gated run. claude_sdk_engine.py itself stays
# identical to the qualified source; the flag is attached from the outside.
owner_engine = claude_cli.claude_engine(system_prompt='hello', tag='chat')
owner_engine.chrome = True
owner_args = extra_args(owner_engine)
check(
    'owner chat options carry --chrome',
    'chrome' in owner_args and owner_args['chrome'] is None,
    owner_args,
)
check(
    '--chrome keeps the system prompt file', 'append-system-prompt-file' in owner_args, owner_args
)
owner_engine._cleanup_tmp()

unmarked_engine = claude_cli.claude_engine(tag='loop:x')
check('a run nobody marked never passes --chrome', 'chrome' not in extra_args(unmarked_engine))
gated_engine = claude_cli.claude_engine(tag='loop:x', allowed_tools=['Read'])
gated_engine.chrome = True
check('a gated run never passes --chrome', 'chrome' not in extra_args(gated_engine))


def chat_engine_in_mode(mode):
    engine = claude_cli.claude_engine(tag='chat')
    engine.chrome = True
    engine.naota_mode = mode
    return engine


for mode in ('suggest', 'auto'):
    limited_engine = chat_engine_in_mode(mode)
    check(
        f'a {mode} turn never passes --chrome (browser tools are not hub tools)',
        'chrome' not in extra_args(limited_engine),
    )
    limited_engine._cleanup_tmp()
full_engine = chat_engine_in_mode('full')
check('a full-access turn passes --chrome', 'chrome' in extra_args(full_engine))
full_engine._cleanup_tmp()


class TrialProfile:
    """A qualification trial supplies its own exact options, with no extra args."""

    @staticmethod
    def options(engine):
        return type('O', (), {'extra_args': {}})()


trial_engine = claude_cli.claude_engine(tag='chat')
trial_engine.chrome = True
trial_engine.trial_profile = TrialProfile()
check(
    'a qualification trial keeps its exact options',
    'chrome' not in (trial_engine._options().extra_args or {}),
)

# Both owner chat paths set the switch on every turn; the channel path sets it
# only for the owner and never for a customer bot.
main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'dashboard chat turn calls _cli_chrome',
    '_cli_fast(cli)\n                _cli_chrome(cli)\n' in main_src,
)
check(
    'channel turn calls _cli_chrome only for the owner',
    '_cli_chrome(cli, owner=not bot)' in main_src,
)

print(f"\n{'ALL OK' if not fails else str(len(fails)) + ' FAIL'}")
sys.exit(1 if fails else 0)
