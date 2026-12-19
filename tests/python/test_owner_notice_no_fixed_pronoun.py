"""Server-built owner notices must not hardcode the Vietnamese first person "mình".

Rule 9 of CLAUDE.md (set by the owner on 2026-09-14): the way Naota addresses someone follows
that person, nothing is fixed. The model already respects a user who chose "em" or "anh", yet
some text is put together by the server itself (a line under the answer, a push into the chat,
an inbox entry) and it always said "mình", so it looked as if Naota had forgotten the choice.
The 0.551.1 version of the background-job note read:

    Mình đang theo dõi việc chạy nền của lượt này:
    - `java 300`

    Xong là mình tự báo về đây, không cần hỏi lại.

That text no longer carries a pronoun. Here every module that once held such a line is parsed,
and any string literal outside a docstring that says "mình" is a failure. "một mình" (alone) is
not a pronoun and is skipped; comments are invisible to the AST anyway. Model prompts that do
need the word sit in ALLOWED with a reason, and an ALLOWED entry nobody matches fails too, so
the exception list stays honest.

    python tests/python/test_owner_notice_no_fixed_pronoun.py      (offline, about a second)
"""

from _paths import SERVER  # noqa: E402
import ast
import os
import re
import tempfile
import unicodedata

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-pronoun-test-'))

failed_labels = []


def report(label: str, ok: bool, detail='') -> None:
    if ok:
        print('ok   ' + label)
        return
    print('FAIL ' + label + f'  {detail}')
    failed_labels.append(label)


# Every module that assembles text for the owner. A new one belongs in this tuple.
MODULES_TO_SCAN = (
    'main.py',
    'background_status.py',
    'memory_receipt.py',
    'workflow_chat.py',
    'resonance.py',
)

# The pronoun itself; a lookbehind keeps "một mình" (alone) out.
PRONOUN = re.compile(r'(?<!một )\bmình\b', re.IGNORECASE)

# Accepted uses, keyed by (module, a snippet of the string). Only model prompts qualify.
ALLOWED = {
    ('main.py', 'kèm vai của mình'): (
        'prompt for a team agent identity, reflexive use ("its role")'
    ),
    ('main.py', 'kết thúc phần của mình'): (
        'TEAM_GITHUB_NOTE prompt for team members, reflexive use ("their part")'
    ),
}

FORBIDDEN_DASHES = ('\u2014', '\u2013')
DOC_OWNERS = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def docstring_of(node):
    """Return the leading string constant of a node body, if there is one."""
    body = getattr(node, 'body', None)
    if not body:
        return None
    first = body[0]
    if not isinstance(first, ast.Expr):
        return None
    value = first.value
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value
    return None


def docstring_ids(tree) -> set:
    ids = set()
    for node in ast.walk(tree):
        if not isinstance(node, DOC_OWNERS):
            continue
        doc = docstring_of(node)
        if doc is not None:
            ids.add(id(doc))
    return ids


def literal_strings(source: str):
    """Each non-docstring string constant as (line, NFC text); f-string pieces count too."""
    tree = ast.parse(source)
    ignored = docstring_ids(tree)
    for node in ast.walk(tree):
        is_text = isinstance(node, ast.Constant) and isinstance(node.value, str)
        if is_text and id(node) not in ignored:
            yield node.lineno, unicodedata.normalize('NFC', node.value)


def strings_with_pronoun(source: str):
    return [(line, text) for line, text in literal_strings(source) if PRONOUN.search(text)]


def pronoun_free(text):
    return PRONOUN.search(text) is None


# ---- Part 1: prove the scanner on a small hand-made module ---------------------------------
CANARY_MODULE = '''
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
canary_texts = [text for _line, text in strings_with_pronoun(CANARY_MODULE)]
report(
    'canary: the old job-tracking wording is flagged in a plain and an f-string',
    len(canary_texts) == 2
    and canary_texts[0].startswith('Mình đang')
    and 'mình tự báo' in canary_texts[1],
    canary_texts,
)
report(
    "canary: docstrings, comments and 'một mình' stay unflagged",
    not any(('không tính' in text) or ('một mình' in text) for text in canary_texts),
    canary_texts,
)


# ---- Part 2: scan the real server modules ---------------------------------------------------
def allowed_keys_for(module, text):
    return [key for key in ALLOWED if key[0] == module and key[1] in text]


matched_allowances = set()
for module in MODULES_TO_SCAN:
    module_source = (SERVER / module).read_text(encoding='utf-8')
    violations = []
    for line, text in strings_with_pronoun(module_source):
        keys = allowed_keys_for(module, text)
        if keys:
            matched_allowances.update(keys)
            continue
        violations.append(f'{module}:{line}: {text[:90]!r}')
    report(
        f"{module}: holds no hardcoded first-person 'mình' "
        '(write it without a pronoun, CLAUDE.md rule 9)',
        not violations,
        '\n      ' + '\n      '.join(violations),
    )

stale_allowances = sorted(
    f'{module}: {snippet!r}'
    for module, snippet in ALLOWED
    if (module, snippet) not in matched_allowances
)
report(
    'each ALLOWED entry is still matched by some string (remove dead ones)',
    not stale_allowances,
    stale_allowances,
)

# ---- Part 3: the reworded notices still say what they used to, in Vietnamese ----------------
import localefmt  # noqa: E402
import background_status  # noqa: E402
import memory_receipt  # noqa: E402
import workflow_chat  # noqa: E402

vietnamese = localefmt.dat_ngon_ngu_yeu_cau('vi')
try:
    promise_text = background_status.promise_note('off')
    memory_text = memory_receipt.claim_note()
    skipped_run_text = workflow_chat.tin_khong_chay('Viết bài')
finally:
    localefmt.bo_ngon_ngu_yeu_cau(vietnamese)


def has_all(text, *pieces):
    return all(piece in text for piece in pieces)


report(
    'promise note: pronoun-free, still says nothing was queued and how to answer',
    pronoun_free(promise_text)
    and has_all(promise_text, 'KHÔNG đặt việc nền nào', 'làm luôn', 'giao việc nền'),
    promise_text,
)
report(
    'memory claim note: pronoun-free, still says memory stayed the same',
    pronoun_free(memory_text) and has_all(memory_text, 'không đổi gì', 'nhớ giúp'),
    memory_text,
)
report(
    'workflow skipped-run line: pronoun-free, still says it replied rather than ran',
    pronoun_free(skipped_run_text) and has_all(skipped_run_text, 'trả lời thay vì chạy', 'chạy:'),
    skipped_run_text,
)

server_main = (SERVER / 'main.py').read_text(encoding='utf-8')
report(
    'job-tracking line in main.py opens without a pronoun',
    'return f"Đang theo dõi việc chạy nền của lượt này:\\n{listing}' in server_main,
)
reworded = (promise_text, memory_text, skipped_run_text)
report(
    'the reworded notices carry no em dash and no en dash',
    not any(dash in text for text in reworded for dash in FORBIDDEN_DASHES),
)

if failed_labels:
    raise SystemExit(f'\nFAIL - test_owner_notice_no_fixed_pronoun: {len(failed_labels)} failed')
print('\nOK - test_owner_notice_no_fixed_pronoun: all passed')
