"""Regression guard: languages are known only to the REGISTRY, not scattered through the code.

    python tests/run.py lang_bat_bien

Why scan the source: the whole multilingual layer promises that language N+1 is new DATA, not
new code. That promise does not keep itself. A few months and a handful of rushed feature fixes,
and someone writes `if lang == "vi"` wherever it is handy, and the third language quietly breaks
right there.

That is the very trap the layer was built to escape. Before the registry, "Vietnamese" lived in
dozens of shapes (`vi-VN` in the voice, `"vi"` for Whisper, `_THU_VN` in the clock,
`toLocaleString("vi-VN")` in the dashboard). Nobody meant it; it piled up one line at a time.

The word "vi" itself is fine. One thing is banned: **branching behaviour on a hard coded language
code**. Anything you need to know about a language, ask `lang_registry`.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parents[2]

ALLOWED_FILES = {
    'server/lang_registry.py',  # the registry, the only place that declares language codes
    'server/lang.py',  # the detector has to compare codes to do its job
    'server/lexicon/__init__.py',
    'server/lexicon/vi.py',
    'server/lexicon/en.py',
}

# Branching on a hard coded language code. Deliberately narrow, comparisons and startswith only:
# matching any string containing "vi" would flag "service", "view" and "vi phạm".
_BRANCH_ON_CODE = re.compile(
    r"""(?x)
    (?:lang|ngon_ngu|language|locale|ma_ngon_ngu)\s*(?:==|!=)\s*["'](?:vi|en)[-_a-zA-Z]*["']
    | ["'](?:vi|en)[-_a-zA-Z]*["']\s*(?:==|!=)\s*(?:lang|ngon_ngu|language|locale)
    | \.startswith\(\s*["'](?:vi|en)["']\s*\)
    """
)
COMMENT_STARTS = ('#', '//', '*')
SKIPPED_FOLDERS = ('__pycache__', 'node_modules')

_failed = []


def check(label, passed, detail=''):
    print(f"       {'ok  ' if passed else 'FAIL'} {label}" + (f'  {detail}' if not passed else ''))
    if not passed:
        _failed.append(label)


def code_lines(folder, suffixes):
    """Yield (relative path, line number, line) for every source line worth scanning."""
    for path in sorted((REPO / folder).rglob('*')):
        if path.suffix not in suffixes or any(part in path.parts for part in SKIPPED_FOLDERS):
            continue
        relative = path.relative_to(REPO).as_posix()
        if relative in ALLOWED_FILES:
            continue
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(text.split('\n'), 1):
            yield relative, number, line


def branching_spots(folder, suffixes):
    found = []
    for relative, number, line in code_lines(folder, suffixes):
        stripped = line.strip()
        # Explanations are welcome: a comment saying "this used to filter `startswith("vi")`"
        # is how the next person learns why it changed. Only running code is inspected.
        if stripped.startswith(COMMENT_STARTS):
            continue
        # Backticks quote code inside prose (a convention of this repo, see README); remove them
        # first, otherwise every good docstring about the old trap would be reported.
        if _BRANCH_ON_CODE.search(re.sub(r'`[^`]*`', '', line)):
            found.append(f'{relative}:{number}  {stripped[:76]}')
    return found


for folder, suffixes in (('server', ('.py',)), ('dashboard', ('.js', '.mjs'))):
    spots = branching_spots(folder, suffixes)
    check(
        f'{folder}/ không rẽ nhánh theo mã ngôn ngữ viết cứng',
        not spots,
        '\n              '.join(spots[:6]),
    )


# == The registry and the lexicons must agree ==
sys.path.insert(0, str(REPO / 'server'))
import lang_registry  # noqa: E402
import lexicon  # noqa: E402

languages = [lang_registry.get(code) for code in lang_registry.ma_list()]

check(
    'mọi ngôn ngữ trong sổ đăng ký đều có đủ trường để dựng prompt',
    all(
        language.nudge and language.weekdays and language.clock_template and language.lang_directive
        for language in languages
    ),
)
check(
    'mọi ngôn ngữ đều khai đủ 7 tên thứ trong tuần',
    all(len(language.weekdays) == 7 for language in languages),
)
check(
    'clock_template khai đủ 4 chỗ điền',
    all(
        all(slot in language.clock_template for slot in ('{hm}', '{weekday}', '{date}', '{tz}'))
        for language in languages
    ),
)

# A lexicon is OPTIONAL by design (gates degrade safely without one), but one that exists must be
# complete: a missing set silently breaks every gate that uses it.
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
if _failed:
    print(f'ĐỎ {len(_failed)} mục: ' + '; '.join(_failed))
    sys.exit(1)
print('Tất cả xanh.')
