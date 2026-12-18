"""Notices the server itself writes to the owner never hardcode the first person "mình".

CLAUDE.md rule 9 (owner, 2026-09-14) says Vietnamese address forms mirror the user; there is
no fixed default. The model honours a user who picked "em" or "anh", but a few lines are
assembled by the SERVER (appended under an answer, pushed into the chat, dropped in the
inbox), and those said "mình" regardless, which read as Naota forgetting the user's choice.
Example from 0.551.1:

    Mình đang theo dõi việc chạy nền của lượt này:
    - `java 300`

    Xong là mình tự báo về đây, không cần hỏi lại.

Those lines are now pronoun-free. This file parses each module that used to contain one and
fails if any non-docstring Vietnamese string says "mình" again ("một mình", meaning "alone",
is fine). Comments never reach the AST. A model prompt that genuinely needs the word is
listed in ALLOWED with the reason, and an ALLOWED entry that stops matching also fails, so
the list cannot go stale.

    python tests/python/test_owner_notice_no_fixed_pronoun.py      (offline, about a second)
"""

from _paths import SERVER  # noqa: E402
import ast
import os
import re
import tempfile
import unicodedata

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-pronoun-test-'))

fails = []


def expect(label: str, passed: bool, note='') -> None:
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  {note}'))
    if not passed:
        fails.append(label)


# Modules that build owner-facing notices. Add a module here when it starts building them.
SCANNED_MODULES = (
    'main.py',
    'background_status.py',
    'memory_receipt.py',
    'workflow_chat.py',
    'resonance.py',
)

# "mình" used as a pronoun; the phrase "một mình" ("alone") is excluded.
FIRST_PERSON = re.compile(r'(?<!một )\bmình\b', re.IGNORECASE)

# (module, identifying snippet) -> reason the word may stay. Model prompts only.
ALLOWED = {
    ('main.py', 'kèm vai của mình'): (
        "model prompt: identity block of a team agent, reflexive 'its own role'"
    ),
    ('main.py', 'kết thúc phần của mình'): (
        "model prompt: TEAM_GITHUB_NOTE for team members, reflexive 'their own part'"
    ),
}

DASHES = ('\u2014', '\u2013')


def first_string_statement(node):
    """The docstring constant of a module/class/function node, or None."""
    if not getattr(node, 'body', None):
        return None
    head = node.body[0]
    if (
        isinstance(head, ast.Expr)
        and isinstance(head.value, ast.Constant)
        and isinstance(head.value.value, str)
    ):
        return head.value
    return None


def docstring_node_ids(tree) -> set:
    owners = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, owners):
            docstring = first_string_statement(node)
            if docstring is not None:
                found.add(id(docstring))
    return found


def string_literals(source: str):
    """Yield (line, NFC text) for each non-docstring string literal, f-string parts included."""
    tree = ast.parse(source)
    skip = docstring_node_ids(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node.lineno, unicodedata.normalize('NFC', node.value)


def pronoun_hits(source: str):
    return [(line, text) for line, text in string_literals(source) if FIRST_PERSON.search(text)]


def says_no_pronoun(text):
    return not FIRST_PERSON.search(text)


# ---- 1. The scanner flags the old wording and ignores what it must ---------------------------
SAMPLE_SOURCE = '''
"""Module docstring: mình không tính."""
def f(x):
    """Docstring: mình không tính."""
    # Comment: mình không tính.
    a = "Mình đang theo dõi việc chạy nền của lượt này:"
    b = f"\\nXong là mình tự báo về đây rồi làm tiếp: {x}"
    c = "Bật AI tự vận hành nếu muốn nó chạy một mình."
    d = "Đang theo dõi việc chạy nền của lượt này:"
    return a, b, c, d
'''
sample_hits = [text for _, text in pronoun_hits(SAMPLE_SOURCE)]
expect(
    'CANARY: the old background-job lines are caught, plain and f-string',
    len(sample_hits) == 2
    and sample_hits[0].startswith('Mình đang')
    and 'mình tự báo' in sample_hits[1],
    sample_hits,
)
expect(
    "CANARY: docstrings, comments and 'một mình' are not counted",
    not any('không tính' in text or 'một mình' in text for text in sample_hits),
    sample_hits,
)

# ---- 2. The real modules hold no hardcoded "mình" -------------------------------------------
allow_entries_used = set()
for module in SCANNED_MODULES:
    source = (SERVER / module).read_text(encoding='utf-8')
    offenders = []
    for line, text in pronoun_hits(source):
        matching = [key for key in ALLOWED if key[0] == module and key[1] in text]
        if matching:
            allow_entries_used.update(matching)
        else:
            offenders.append(f'{module}:{line}: {text[:90]!r}')
    expect(
        f"{module}: no hardcoded first-person 'mình' in a string "
        '(rewrite without a pronoun, see CLAUDE.md rule 9)',
        not offenders,
        '\n      ' + '\n      '.join(offenders),
    )

unused_allow = sorted(f'{key[0]}: {key[1]!r}' for key in ALLOWED if key not in allow_entries_used)
expect(
    'every ALLOW entry still matches a string (drop the ones that no longer do)',
    not unused_allow,
    unused_allow,
)

# ---- 3. The rewritten notices still carry their message in Vietnamese ------------------------
import localefmt  # noqa: E402
import background_status  # noqa: E402
import memory_receipt  # noqa: E402
import workflow_chat  # noqa: E402

language_token = localefmt.dat_ngon_ngu_yeu_cau('vi')
try:
    promise_note = background_status.promise_note('off')
    claim_note = memory_receipt.claim_note()
    not_run_note = workflow_chat.tin_khong_chay('Viết bài')
finally:
    localefmt.bo_ngon_ngu_yeu_cau(language_token)

expect(
    'promise note: no pronoun, still says no work was queued and what to reply',
    says_no_pronoun(promise_note)
    and 'KHÔNG đặt việc nền nào' in promise_note
    and 'làm luôn' in promise_note
    and 'giao việc nền' in promise_note,
    promise_note,
)
expect(
    'memory claim note: no pronoun, still says memory did not change',
    says_no_pronoun(claim_note) and 'không đổi gì' in claim_note and 'nhớ giúp' in claim_note,
    claim_note,
)
expect(
    "workflow 'not run' line: no pronoun, still says it answered instead of running",
    says_no_pronoun(not_run_note)
    and 'trả lời thay vì chạy' in not_run_note
    and 'chạy:' in not_run_note,
    not_run_note,
)

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
expect(
    'background-job tracking line starts without a pronoun',
    'return f"Đang theo dõi việc chạy nền của lượt này:\\n{listing}' in main_source,
)
expect(
    'no em dash or en dash in the rewritten lines',
    not any(dash in note for note in (promise_note, claim_note, not_run_note) for dash in DASHES),
)

if fails:
    raise SystemExit(f'\nFAIL - test_owner_notice_no_fixed_pronoun: {len(fails)} failed')
print('\nOK - test_owner_notice_no_fixed_pronoun: all passed')
