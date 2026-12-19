"""The Claude Code card on the Models page.

What was seen: with no `claude` binary, the card printed the same long "CLI not installed" text
three times (the status line, the yellow box, and the message after Sign in), crammed into a
narrow column between stretched buttons. It also offered a Sign in button that could only fail,
said "sign-in is done", and still showed a version line with an Update button.

    python tests/python/test_models_claude_card_0211.py
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / 'server'
sys.path.insert(0, str(SERVER))

failed = []


def check(label, passed, detail=''):
    note = f'  ({detail})' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


def between(text, start_marker, end_marker):
    """The slice of `text` from start_marker up to (not including) the next end_marker."""
    start = text.index(start_marker)
    return text[start : text.index(end_marker, start)]


# Part 1: the server says plainly that the CLI is missing.
import claude_cli  # noqa: E402

real_finder = claude_cli.find_claude_cli
claude_cli.find_claude_cli = lambda: None
try:
    status = claude_cli.auth_status(bo_qua_cache=True)
finally:
    claude_cli.find_claude_cli = real_finder
check(
    'missing CLI is flagged as cli_missing',
    status.get('cli_missing') is True and status.get('connected') is False,
)
check(
    'the full message is still there for callers that print it',
    'npm install -g @anthropic-ai/claude-code' in status.get('error', ''),
)

main_text = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'provider label no longer says OAuth (Naota never reads that token)',
    '_provider_card("anthropic-cli", "Claude Code", "cli"' in main_text,
)
check(
    'Claude and Codex cards learn whether this is the Docker build',
    '"docker": deploy_info.deploy_mode() == "docker"' in main_text
    and main_text.count('item.update(_install_hint(find_') == 2,
)
check(
    'and which variable points at the binary',
    all(
        hint in main_text
        for hint in ('/claude-code", "NAOTA_CLAUDE_BIN")', '/codex", "NAOTA_CODEX_BIN")')
    ),
)

# Part 2: the card itself.
console = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
card = between(console, 'async function refreshClaudeCard(', '// ---- Long-lived Claude token')
# The buttons and the message line of every signed-out or connected state come from one connect gate.
token_box = between(console, 'function claudeTokenBox(', 'function bindClaudeToken(')
no_cli_branch = between(card, 'if (d.cli_missing) {', '// KHÔNG hỏi được')
check('missing CLI has its own state', 'st_no_cli' in no_cli_branch)
check(
    'and that state offers no Sign in button',
    'cliRecheck' in no_cli_branch and 'cliLogin' not in no_cli_branch,
)
check(
    'a check that disagrees with the drawn card redraws the tab once',
    all(part in card for part in ('el._cliRedrawn', 'renderModelsCloudTab(el)')),
)
check(
    'messages are a full-width line, not a span inside the button row',
    '<span id="cliMsg"' not in card
    and '<span id="cliTokMsg"' not in token_box
    and token_box.count('<div id="cliTokMsg" class="prov-msg">') == 3,
)
check('buttons sit in their own row', (card + token_box).count('<div class="prov-action">') >= 4)
check(
    'the status line no longer prints the raw CLI error',
    not re.search(r"['\"]○ ['\"] \+ esc\(\w+\.error\)", card),
)
check(
    'the update row hides when there is no CLI',
    "pane.style.display = data.cli_missing ? 'none' : ''" in card,
)
install_box = between(console, 'const cliWarn = (label) => {', "if (p.kind === 'oauth') {")
check(
    'install box: one path, Docker or manual',
    all(part in install_box for part in ('p.docker', 'models.cliw_docker', 'models.cliw_manual')),
)
check(
    "install box no longer claims 'sign-in is done' on the Claude card",
    "on && p.kind === 'oauth'" in install_box and 'cli_missing2' not in install_box,
)
check(
    'the PATH and Windows detail is folded away',
    '<details' in install_box and 'models.cliw_help' in install_box,
)
check(
    'the Grok card shows one install hint, not two',
    not re.search(r"cliWarn\(['\"]grok['\"]\)", console),
)
# The shield turned into the provider logo with a state dot, and that dot stays grey here.
check(
    'the state dot is not green on a card whose CLI is missing',
    '${logoTile(p, p.cli_found !== false)}' in console,
)

# Part 3: the stylesheet.
css = (ROOT / 'dashboard' / 'console.css').read_text(encoding='utf-8')
check(
    'the button row wraps and does not stretch buttons',
    bool(re.search(r'\.prov-action \{[^}]*flex-wrap: wrap;[^}]*align-items: center;', css)),
)
TEXT_CLASSES = (
    '.prov-status',
    '.prov-note',
    '.prov-steps',
    '.prov-msg',
    '.prov-kind',
    '.prov-badge',
    '.prov-auth-title',
    '.prov-auth-note',
    '.prov-auth-opt',
    '.prov-auth-warn',
)
for selector in TEXT_CLASSES:
    size = re.search(re.escape(selector) + r' \{[^}]*font-size: (\d+(?:\.\d+)?)px', css)
    pixels = size.group(1) if size else None
    check(f'{selector} text is at least 16px', pixels is not None and float(pixels) >= 16, pixels)
check(
    'provider buttons are 16px',
    '.prov-action .gcard-btn { width: auto; flex: 0 0 auto; margin-top: 0; font-size: 16px; }'
    in css,
)
check(
    'commands do not break mid-word',
    'break-all' not in between(css, '.prov-steps {', '/* Nguồn xác thực'),
)

# Part 4: the interface strings.
NEEDED_KEYS = (
    'cliw_on',
    'cliw_off',
    'cliw_off_key',
    'cliw_docker',
    'cliw_manual',
    'cliw_after',
    'cliw_after_plain',
    'cliw_help_q',
    'cliw_help',
)
for lang in ('vi', 'en'):
    strings = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    for key in NEEDED_KEYS:
        check(f'{lang}: models.{key}', bool(strings.get(f'models.{key}')))
    leftovers = [n for n in (2, 3, 4) if f'models.cli_missing{n}' in strings]
    check(f'{lang}: the old fragments are gone', not leftovers)
    check(f'{lang}: login note has no arrow chain', '→' not in strings['models.cli_login_note'])

if failed:
    print(f'\nFAIL {len(failed)}: ' + ', '.join(failed))
    sys.exit(1)
print('\nOK - test_models_claude_card_0211: all pass')
