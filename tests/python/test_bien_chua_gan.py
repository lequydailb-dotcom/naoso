"""Finds unassigned-variable and missing-name bugs, a kind of error the old CI was blind to.

    python tests/run.py bien_chua_gan

Why this file exists. An earlier release added a per-turn token counter: `_ctx_in = 0` declared
in `_do_turn`, then `_ctx_in += ...` in three engine branches. Two of the branches added to it
directly inside `_do_turn` and worked. The Codex branch (ChatGPT plan) added to it inside the
inner function `_consume_codex`, which declared only `nonlocal final_text`. With `_ctx_in` missing
from that nonlocal line, Python treats it as a LOCAL of the inner function, so `+=` reads a
variable that has no value yet:

    UnboundLocalError: cannot access local variable '_ctx_in' where it is not associated with a value

It went off just as Codex finished answering, so EVERY chat turn on the ChatGPT plan failed: the
answer already streamed to the screen was not saved and the user saw only "Processing error"."""

from _paths import ROOT, SERVER  # noqa: E402  (also puts server/ on sys.path)
import ast
import builtins
import symtable
import sys

failed = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


# The source trees that really run. tests/ is left out on purpose: tests like scope shortcuts for
# brevity, and those can only break the test itself, never a user's server.
SOURCE_TREES = [SERVER, ROOT / 'system' / 'plugins', ROOT / 'tools']

ALWAYS_DEFINED = set(dir(builtins)) | {
    '__file__',
    '__name__',
    '__doc__',
    '__package__',
    '__spec__',
    '__loader__',
    '__builtins__',
    '__debug__',
}

# ---- scanner 1: a nested function does `+=` on a parent's variable with no nonlocal ----

# In Python 3 the variable of a list/set/dict comprehension or a generator has a scope of its OWN
# and never leaks out. Collecting names inside them would make the scanner invent problems: a
# module-level `X = [f(n) for n in ...]` would look like "the module has a variable n", and every
# function counting with `n += 1` would be flagged for a missing nonlocal. That really happened
# (git_brain.py).
OWN_SCOPE_NODES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda)
FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
BINDING_STATEMENTS = (
    ast.Assign,
    ast.AnnAssign,
    ast.For,
    ast.AsyncFor,
    ast.With,
    ast.AsyncWith,
    ast.NamedExpr,
)


class FunctionScope:
    """What one function (or the module) binds, declares and accumulates into."""

    def __init__(self, node, parent):
        self.node = node
        self.parent = parent
        self.children = []
        self.bound = set()
        self.declared = set()
        self.params = set()
        self.augmented = []
        if parent is not None:
            parent.children.append(self)

    @property
    def label(self):
        return getattr(self.node, 'name', '<module>')


def stored_names(statement):
    """Names a statement assigns, without stepping into comprehensions or lambdas."""
    names = []
    to_visit = [statement]
    while to_visit:
        node = to_visit.pop()
        to_visit.extend(
            child for child in ast.iter_child_nodes(node) if not isinstance(child, OWN_SCOPE_NODES)
        )
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.append(node.id)
    return names


def parameter_names(function):
    spec = function.args
    names = [arg.arg for arg in [*spec.posonlyargs, *spec.args, *spec.kwonlyargs]]
    names += [extra.arg for extra in (spec.vararg, spec.kwarg) if extra]
    return names


def build_scope(node, parent=None):
    scope = FunctionScope(node, parent)
    if isinstance(node, FUNCTION_NODES):
        scope.params.update(parameter_names(node))

    def visit(current):
        for child in ast.iter_child_nodes(current):
            if isinstance(child, FUNCTION_NODES):
                scope.bound.add(child.name)
                build_scope(child, scope)
                continue
            if isinstance(child, ast.Lambda):
                continue
            if isinstance(child, ast.ClassDef):
                scope.bound.add(child.name)
                continue
            if isinstance(child, (ast.Nonlocal, ast.Global)):
                scope.declared.update(child.names)
            elif isinstance(child, ast.AugAssign) and isinstance(child.target, ast.Name):
                scope.bound.add(child.target.id)
                scope.augmented.append((child.target.id, child.lineno))
            elif isinstance(child, BINDING_STATEMENTS):
                scope.bound.update(stored_names(child))
            visit(child)

    visit(node)
    return scope


def report_missing_nonlocal(scope, file_name, problems):
    for name, line in scope.augmented:
        if name in scope.declared or name in scope.params:
            continue
        owner = scope.parent
        while owner is not None and name not in owner.bound and name not in owner.params:
            owner = owner.parent
        if owner is not None:
            problems.append(
                f"{file_name}:{line} '{name}' trong {scope.label}() cộng dồn vào biến của "
                f'{owner.label}() mà thiếu nonlocal'
            )
    for child in scope.children:
        report_missing_nonlocal(child, file_name, problems)


def scan_nonlocal(source_text: str, file_name: str) -> list:
    problems = []
    report_missing_nonlocal(build_scope(ast.parse(source_text)), file_name, problems)
    return problems


# ---- scanner 2: global names that do not exist ----
def report_unknown_globals(table, module_names, file_name, problems):
    if table.get_type() != 'module':
        for symbol in table.get_symbols():
            # Global and never assigned means the name is only READ as a global. If the module
            # does not define it and it is no builtin, running that code raises NameError.
            if not symbol.is_global() or symbol.is_assigned():
                continue
            name = symbol.get_name()
            if name not in module_names and name not in ALWAYS_DEFINED:
                problems.append(
                    f"{file_name}: {table.get_name()}() dùng tên '{name}' "
                    f'không có ở scope module (quanh dòng {table.get_lineno()})'
                )
    for child in table.get_children():
        report_unknown_globals(child, module_names, file_name, problems)


def quet_ten_toan_cuc(source_text: str, file_name: str) -> list:
    problems = []
    module_table = symtable.symtable(source_text, file_name, 'exec')
    module_names = {symbol.get_name() for symbol in module_table.get_symbols()}
    report_unknown_globals(module_table, module_names, file_name, problems)
    return problems


# ---- part 1: the scanners check themselves ----
# Each must fire on two code samples that really were broken (a missing nonlocal, an unknown
# global) and stay quiet on the fixed versions.
BROKEN_NONLOCAL = """
async def run_turn():
    tokens_in = 0
    answer_text = ''

    async def consume_stream(prompt):
        nonlocal answer_text
        tokens_in += 5

    await consume_stream('x')
"""
FIXED_NONLOCAL = BROKEN_NONLOCAL.replace('nonlocal answer_text', 'nonlocal answer_text, tokens_in')
FIXED_GLOBAL = """
import sys


def save(item):
    return item


def push(item):
    try:
        save(item)
    except Exception as exc:
        print(exc, file=sys.stderr)
"""
BROKEN_GLOBAL = FIXED_GLOBAL.replace('import sys\n', '')

# A real false alarm (git_brain.py): a module-level comprehension variable was taken for a module
# variable, and every function counting with that name was reported as missing nonlocal. Python 3
# comprehension variables never leak out, so that report was wrong.
COMPREHENSION_SAMPLE = """
LABELS = [str(n) for n in range(3)]
PAIRS = {key: value for key, value in ()}


def total():
    n = 0
    for value in (1, 2):
        n += value
    return n
"""
check(
    'NO false alarm when a comprehension variable shares a name with a counter in a function',
    scan_nonlocal(COMPREHENSION_SAMPLE, 'mau') == [],
)
check(
    'the scanner FINDS the missing nonlocal (the original bug)',
    len(scan_nonlocal(BROKEN_NONLOCAL, 'mau')) == 1,
)
check('and stays quiet once nonlocal is declared', scan_nonlocal(FIXED_NONLOCAL, 'mau') == [])
check(
    'the scanner FINDS a global name that does not exist',
    any("'sys'" in problem for problem in quet_ten_toan_cuc(BROKEN_GLOBAL, 'mau')),
)
check('and stays quiet once the name is imported', quet_ten_toan_cuc(FIXED_GLOBAL, 'mau') == [])

# Locals, parameters and loop variables must not be flagged for nothing: a scanner that cries wolf
# gets switched off next time, and then the guard rail is gone for good.
PLAIN_COUNTER = 'def f():\n    n = 0\n    for i in [1]:\n        n += i\n    return n'
PLAIN_PARAMS = 'def f(a, *b, **c):\n    d = a\n    return [d for _ in b] + list(c)'
check(
    'ordinary local variables are not flagged',
    scan_nonlocal(PLAIN_COUNTER, 'm') == [] and quet_ten_toan_cuc(PLAIN_PARAMS, 'm') == [],
)

# ---- part 2: scan the real source ----
source_files = [
    path
    for tree in SOURCE_TREES
    if tree.is_dir()
    for path in sorted(tree.rglob('*.py'))
    if '__pycache__' not in path.parts
]
check('source trees to scan were found', len(source_files) > 20)

nonlocal_problems, global_problems, unreadable = [], [], []
for path in source_files:
    relative = str(path.relative_to(ROOT))
    try:
        text = path.read_text(encoding='utf-8')
    except Exception as exc:
        unreadable.append(f'{relative}: không đọc được ({type(exc).__name__})')
        continue
    try:
        nonlocal_problems += scan_nonlocal(text, relative)
        global_problems += quet_ten_toan_cuc(text, relative)
    except SyntaxError as exc:
        unreadable.append(f'{relative}: cú pháp hỏng dòng {exc.lineno}')

for problem in nonlocal_problems + global_problems + unreadable:
    print('     -> ' + problem)
check('no source file has broken syntax', not unreadable)
check(
    'no nested function accumulates into a parent variable without nonlocal', not nonlocal_problems
)
check('no function uses a global name that does not exist', not global_problems)

# ---- part 3: pin the two places that were fixed, so removing them is noticed at once ----
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
# The Codex turn lives in _codex_run_once, _codex_final and _turn_lane_codex: none of them may lean
# on nonlocal (other engines' closures still may, so the check is limited to these three).
CODEX_FUNCTIONS = {'_codex_run_once', '_codex_final', '_turn_lane_codex'}
codex_definitions = [
    node
    for node in ast.walk(ast.parse(main_source))
    if isinstance(node, FUNCTION_NODES) and node.name in CODEX_FUNCTIONS
]
uses_nonlocal = any(
    isinstance(inner, ast.Nonlocal)
    for function in codex_definitions
    for inner in ast.walk(function)
)
check(
    'CANARY: Codex adds tokens to an attribute of the turn, not through a nonlocal',
    't.tokens_in += int(ev.get("tokens_in", 0) or 0)' in main_source
    and len(codex_definitions) == len(CODEX_FUNCTIONS)
    and not uses_nonlocal,
)
check(
    'CANARY: main.py imports sys at module level',
    any(line.strip() == 'import sys' for line in main_source.split('\n')[:60]),
)

print(('\nFAILED: ' + ', '.join(failed)) if failed else '\nAll passed')
sys.exit(1 if failed else 0)
