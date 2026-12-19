"""`env.example` must be MACHINE-readable: NAME=value lines only, not a single comment.

Run with: python tests/run.py env_example

A real bug, and the SECOND time. Deploy platforms (Hostinger's Docker Manager, the Environment
panel of similar hosts) scan the config files of a repo and pour their content straight into the
Environment box. They split EVERY line containing `=` at its first `=` and treat the left side as
the variable name. Comment lines get split just the same, so:

    # ==========================================   ->  the variable is named "#"
    # NAOTA_HOST=127.0.0.1                         ->  the variable is named "# NAOTA_HOST"
    # Mặc định: bind KHÔNG phải loopback -> tự bật  ->  cut at the "=" mid-sentence

The previous `env.example` had 25 comment lines with an `=`; three `# ===` lines shared a name
and collapsed into one, giving exactly **23 red "invalid variable name" entries** on every new
machine. Nothing broke functionally, but the platform BLOCKED the deploy until each was deleted
by hand.

The first fix (0.5x, see CHANGELOG) RENAMED `.env.example` to `env.example` so the scanner would
skip it. Not enough: people can still open the file and paste it into the Environment box, and
another scanner may pick up names without a leading dot. This fix goes into the content: **the
file has nothing left to misread.**

The per-variable explanations are not lost; they live in `docs/16-cau-hinh-env.md` (English:
`docs/en/16-env-configuration.md`), a 241-line document with tables, far more complete than the
old comment block and the place people actually look things up.

Why a test rather than a note in the docs: that comment block grows back naturally. Whoever adds
a variable wants to explain it right there, and nobody remembers the Environment box of a deploy
platform they do not use.
"""

from _paths import ROOT  # noqa: E402,F401
import re
import sys

failed_checks = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


ASSIGNMENT_LINE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=.*$')
VALID_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

example_path = ROOT / 'env.example'
check('env.example exists', example_path.is_file())
raw_text = example_path.read_text(encoding='utf-8')
lines = raw_text.splitlines()
filled_lines = [line for line in lines if line.strip()]


def numbered(predicate):
    return [(number, line) for number, line in enumerate(lines, start=1) if predicate(line)]


# Part 1, the main rule: every line is NAME=value or blank.
malformed = numbered(lambda line: line.strip() and not ASSIGNMENT_LINE.match(line))
check(f'every line has the NAME=value shape (bad: {malformed[:3]})', not malformed)

comments = numbered(lambda line: line.lstrip().startswith('#'))
check(f'NO comment line is left (still there: {comments[:3]})', not comments)

check(
    'no line starts with whitespace (the scanner would cut the left side wrong)',
    not [line for line in lines if line != line.lstrip()],
)


# Part 2: replay EXACTLY how a naive scanner reads the file.
#
# This is the real probe: rebuild the algorithm that produced the 23 red variables and confirm it
# now yields no bad name. A replay rather than a syntax check, because the rule in part 1 could
# pass while an odd character still produced a bad name.


def naive_scan(text):
    """Split EVERY line containing `=` at its first `=` and return the would-be variable names."""
    return [line.split('=', 1)[0] for line in text.splitlines() if '=' in line]


def bad_names(names):
    return [name for name in names if not VALID_NAME.match(name)]


scanned = naive_scan(raw_text)
scanned_bad = bad_names(scanned)
check(f'the naive scanner produces NO bad variable name (bad: {scanned_bad[:5]})', not scanned_bad)
check('and it still reads every real variable', len(scanned) == len(filled_lines))

# The OLD shape must turn this probe red, otherwise the probe proves nothing.
OLD_SHAPE = '# ==========================\n# NAOTA_HOST=127.0.0.1\nWORKSPACE_NAME=NAOTA\n'
check(
    "CANARY: the replay catches the old version's exact failure",
    bad_names(naive_scan(OLD_SHAPE)) == ['# ', '# NAOTA_HOST'],
)


# Part 3, content: only variables that are harmless when set EXPLICITLY.
#
# Why not list every variable in the sample: `install.sh` copies this file verbatim to `.env`,
# and Docker Compose reads `.env` to fill ${...}. A variable present there IS SET FOR REAL and
# overrides what Docker would choose. Shipping `NAOTA_HOST=127.0.0.1` makes the container listen
# on loopback where nobody can reach it, the very situation the commented sample line existed to
# avoid, and why the whole old block had to be commented. With comments gone, the only correct
# option is to NOT list them and keep only variables whose explicit value equals the default.

variables = dict(line.split('=', 1) for line in filled_lines)
MUST_NOT_PRESET = (
    'NAOTA_HOST',
    'NAOTA_PORT',
    'NAOTA_STATE_DIR',
    'BRAINS_DIR',
    'BRAIN_PATH',
    'OBSIDIAN_VAULT_PATH',
    'CLAUDE_CWD',
    'NAOTA_REQUIRE_LOGIN',
    'NAOTA_SECURE_COOKIE',
)
for forbidden in MUST_NOT_PRESET:
    check(
        f'{forbidden} is NOT preset (an explicit value overrides what Docker picks)',
        forbidden not in variables,
    )

check(
    'no admin password is preset (install.sh generates one and writes it to .env)',
    'NAOTA_ADMIN_PASSWORD' not in variables,
)
check(
    'the basic display variables remain', 'WORKSPACE_NAME' in variables and 'USER_NAME' in variables
)
check('the voice settings remain', 'TTS_VOICE' in variables and 'TTS_RATE' in variables)


# Part 4: the explanations must live on somewhere else.
docs_dir = ROOT / 'docs'
vi_doc = docs_dir / '16-cau-hinh-env.md'
en_doc = docs_dir / 'en' / '16-env-configuration.md'
check('the environment variable reference (VI) still exists', vi_doc.is_file())
check('the environment variable reference (EN) still exists', en_doc.is_file())

vi_text = vi_doc.read_text(encoding='utf-8') if vi_doc.is_file() else ''
# Every variable the old comment block explained must be findable in the doc, or this cleanup
# would have deleted knowledge instead of moving it.
DOCUMENTED = (
    'NAOTA_HOST',
    'NAOTA_PORT',
    'NAOTA_REQUIRE_LOGIN',
    'NAOTA_ADMIN_USER',
    'NAOTA_ADMIN_PASSWORD',
    'NAOTA_SETUP_2FA',
    'NAOTA_SECURE_COOKIE',
    'NAOTA_ALLOWED_HOSTS',
    'WATCHTOWER_TOKEN',
    'NAOTA_AUTO_UPDATE',
    'NAOTA_AUTO_UPDATE_INTERVAL',
    'CLAUDE_CWD',
    'BRAINS_DIR',
    'OBSIDIAN_VAULT_PATH',
    'BRAIN_PATH',
    'NAOTA_STATE_DIR',
    'NAOTA_ENABLE_USER_PLUGINS',
)
for documented in DOCUMENTED:
    check(f'{documented} is still explained in docs/16-cau-hinh-env.md', documented in vi_text)

vi_readme = (docs_dir / 'i18n' / 'vi' / 'README.md').read_text(encoding='utf-8')
en_readme = (ROOT / 'README.en.md').read_text(encoding='utf-8')
check(
    'the README points at the full reference',
    '16-cau-hinh-env' in vi_readme and '16-env-configuration' in en_readme,
)

print()
if failed_checks:
    print(f'THẤT BẠI {len(failed_checks)}: {failed_checks}')
    sys.exit(1)
print('OK - test_env_example_may_doc_duoc: tất cả pass')
