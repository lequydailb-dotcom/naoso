"""Guard: only the language REGISTRY knows which languages exist; the code around it must not.

    python tests/run.py lang_bat_bien

Why this reads the source: the multilingual layer promises that adding one more language means
adding DATA, never code. Nothing keeps that promise on its own. Give it a few months and some
hurried fixes, and somebody drops an `if lang == "vi"` wherever it is convenient, and the next
language silently stops working at that very line.

The layer exists to get out of exactly that. Before the registry, "Vietnamese" was spelled in
dozens of ways (`vi-VN` for the voice, `"vi"` for Whisper, `_THU_VN` for the clock,
`toLocaleString("vi-VN")` in the dashboard). No one planned it; it grew one line at a time.

Writing "vi" is not the problem. The one thing ruled out is **choosing behaviour by comparing
against a language code typed into the code**. Whatever you need to know about a language, ask
`lang_registry` for it.
"""

from _paths import ROOT  # noqa: E402
from _paths import SERVER  # noqa: E402
import re
import sys

ALLOWED_FILES = {
    'server/lang_registry.py',  # the registry: the single place that declares language codes
    'server/lang.py',  # the detector cannot work without comparing codes
    'server/lexicon/__init__.py',
    'server/lexicon/vi.py',
    'server/lexicon/en.py',
}

# A branch on a language code typed into the source. Kept narrow on purpose (comparisons and
# startswith only), since flagging every string with "vi" in it would hit "service", "view" and
# "vi phạm".
_BRANCH_ON_CODE = re.compile(
    r"""(?x)
    (?:lang|ngon_ngu|language|locale|ma_ngon_ngu)\s*(?:==|!=)\s*["'](?:vi|en)[-_a-zA-Z]*["']
    | ["'](?:vi|en)[-_a-zA-Z]*["']\s*(?:==|!=)\s*(?:lang|ngon_ngu|language|locale)
    | \.startswith\(\s*["'](?:vi|en)["']\s*\)
    """
)
COMMENT_STARTS = ('#', '//', '*')
SKIPPED_FOLDERS = ('__pycache__', 'node_modules')
INLINE_CODE = re.compile(r'`[^`]*`')
SCANNED = (('server', ('.py',)), ('dashboard', ('.js', '.mjs')))

failures = []


def check(label, passed, detail=''):
    mark = 'ok  ' if passed else 'FAIL'
    print(f'       {mark} {label}' + ('' if passed else f'  {detail}'))
    if not passed:
        failures.append(label)


def scanned_files(folder, suffixes):
    """Every source file under `folder` with one of `suffixes`, except allowed and vendored ones."""
    for path in sorted((ROOT / folder).rglob('*')):
        if path.suffix not in suffixes:
            continue
        if any(part in path.parts for part in SKIPPED_FOLDERS):
            continue
        relative = path.relative_to(ROOT).as_posix()
        if relative not in ALLOWED_FILES:
            yield relative, path


def code_lines(folder, suffixes):
    """Yield (relative path, line number, line) for each line that should be looked at."""
    for relative, path in scanned_files(folder, suffixes):
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(text.split('\n'), 1):
            yield relative, number, line


def branching_spots(folder, suffixes):
    spots = []
    for relative, number, line in code_lines(folder, suffixes):
        stripped = line.strip()
        # Comments may describe the old trap: a note that something "used to filter
        # `startswith("vi")`" is how the next reader learns why it changed. Only live code counts.
        if stripped.startswith(COMMENT_STARTS):
            continue
        # This repo quotes code in prose with backticks (see README). Drop those quotes first, or
        # every good docstring explaining the old trap would be flagged.
        if _BRANCH_ON_CODE.search(INLINE_CODE.sub('', line)):
            spots.append(f'{relative}:{number}  {stripped[:76]}')
    return spots


for folder, suffixes in SCANNED:
    spots = branching_spots(folder, suffixes)
    check(
        f'{folder}/ không rẽ nhánh theo mã ngôn ngữ viết cứng',
        not spots,
        '\n              '.join(spots[:6]),
    )


# --- The registry and the lexicons have to agree with each other ---
sys.path.insert(0, str(SERVER))
import lang_registry  # noqa: E402
import lexicon  # noqa: E402

registered = [lang_registry.get(code) for code in lang_registry.ma_list()]
CLOCK_SLOTS = ('{hm}', '{weekday}', '{date}', '{tz}')


def prompt_ready(language):
    return (
        language.nudge and language.weekdays and language.clock_template and language.lang_directive
    )


check(
    'mọi ngôn ngữ trong sổ đăng ký đều có đủ trường để dựng prompt',
    all(prompt_ready(language) for language in registered),
)
check(
    'mọi ngôn ngữ đều khai đủ 7 tên thứ trong tuần',
    all(len(language.weekdays) == 7 for language in registered),
)
check(
    'clock_template khai đủ 4 chỗ điền',
    all(all(slot in language.clock_template for slot in CLOCK_SLOTS) for language in registered),
)

# A lexicon is OPTIONAL by design (the gates fall back safely without one), but a lexicon that
# does exist has to be complete: one missing set quietly breaks every gate that reads it.
check(
    'lexicon nào đã có thì phải khai đủ tập bắt buộc',
    all(
        all(hasattr(lexicon.get(code), field) for field in lexicon.BAT_BUOC)
        for code in lexicon.ma_list()
    ),
)
check(
    'mỗi lexicon phải khai được cho một ngôn ngữ CÓ trong sổ đăng ký',
    all(lang_registry.duoc_ho_tro(code) for code in lexicon.ma_list()),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
