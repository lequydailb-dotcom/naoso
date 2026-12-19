"""Catches unassigned-variable and non-existent-name bugs, a class of error the old CI could not see.

    python tests/run.py bien_chua_gan

Why this file exists. An earlier version added a per-turn token counter: `_ctx_in = 0` declared in
`_do_turn`, then `_ctx_in += ...` in three engine branches. Two branches added directly inside
`_do_turn` and worked. The Codex branch (ChatGPT plan) added inside the inner function
`_consume_codex`, which only declared `nonlocal final_text`. Without `_ctx_in` on the nonlocal
line Python treats it as a LOCAL of the inner function, so `+=` reads an unassigned variable:

    UnboundLocalError: cannot access local variable '_ctx_in' where it is not associated with a value

It blew up right when Codex finished answering, so EVERY chat turn through the ChatGPT plan failed:
the answer already streamed to the screen was not saved and the user only saw "Processing error"."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import builtins
import symtable
import sys

_failures = []


def record(name, passed):
    print(('ok   ' if passed else 'FAIL ') + name)
    if not passed:
        _failures.append(name)


# The source trees that really run. tests/ is deliberately NOT in this list: tests like to use scope
# tricks for brevity, and those only break the test itself, not a user's server.
CAY_MA = [SERVER, ROOT / 'system' / 'plugins', ROOT / 'tools']

_TEN_SAN = set(dir(builtins)) | {
    '__file__',
    '__name__',
    '__doc__',
    '__package__',
    '__spec__',
    '__loader__',
    '__builtins__',
    '__debug__',
}


# Scanner 1: a nested function does `+=` on a parent function's variable without declaring nonlocal.
class _Scope:
    def __init__(self, node, parent):
        self.node, self.cha, self.con = node, parent, []
        self.gan = set()
        self.khai = set()
        self.tham_so = set()
        self.cong_don = []
        if parent is not None:
            parent.con.append(self)


# In Python 3 the loop variable of a list/set/dict comprehension or generator has its OWN scope and
# does not leak into the enclosing one. Walking into those to collect names makes the scanner invent
# false positives: a module-level `X = [f(n) for n in ...]` would look like "the module has a
# variable n", and every function counting with `n += 1` would be flagged for forgetting nonlocal.
# That exact case happened (git_brain.py).
_KHONG_VAO = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda)


def _ten_bi_gan(node):
    errors_out = []
    pending = [node]
    while pending:
        current = pending.pop()
        for child_scope in ast.iter_child_nodes(current):
            if isinstance(child_scope, _KHONG_VAO):
                continue
            pending.append(child_scope)
        if isinstance(current, ast.Name) and isinstance(current.ctx, ast.Store):
            errors_out.append(current.id)
    return errors_out


def _collect_scope(node, parent=None):
    scope_tab = _Scope(node, parent)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        arguments = node.args
        for arg in list(arguments.posonlyargs) + list(arguments.args) + list(arguments.kwonlyargs):
            scope_tab.tham_so.add(arg.arg)
        if arguments.vararg:
            scope_tab.tham_so.add(arguments.vararg.arg)
        if arguments.kwarg:
            scope_tab.tham_so.add(arguments.kwarg.arg)

    def di(n):
        for child_scope in ast.iter_child_nodes(n):
            if isinstance(child_scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope_tab.gan.add(child_scope.name)
                _collect_scope(child_scope, scope_tab)
                continue
            if isinstance(child_scope, ast.Lambda):
                continue
            if isinstance(child_scope, ast.ClassDef):
                scope_tab.gan.add(child_scope.name)
                continue
            if isinstance(child_scope, (ast.Nonlocal, ast.Global)):
                scope_tab.khai.update(child_scope.names)
            elif isinstance(child_scope, ast.AugAssign) and isinstance(
                child_scope.target, ast.Name
            ):
                scope_tab.gan.add(child_scope.target.id)
                scope_tab.cong_don.append((child_scope.target.id, child_scope.lineno))
            elif isinstance(
                child_scope,
                (
                    ast.Assign,
                    ast.AnnAssign,
                    ast.For,
                    ast.AsyncFor,
                    ast.With,
                    ast.AsyncWith,
                    ast.NamedExpr,
                ),
            ):
                for t in _ten_bi_gan(child_scope):
                    scope_tab.gan.add(t)
            di(child_scope)

    di(node)
    return scope_tab


def _inspect_scope(scope_tab, file_name, errors_out):
    for rel_name, dong in scope_tab.cong_don:
        if rel_name in scope_tab.khai or rel_name in scope_tab.tham_so:
            continue
        parent = scope_tab.cha
        while parent is not None:
            if rel_name in parent.gan or rel_name in parent.tham_so:
                errors_out.append(
                    f"{file_name}:{dong} '{rel_name}' trong "
                    f"{getattr(scope_tab.node, 'name', '<module>')}() cộng dồn vào biến của "
                    f"{getattr(parent.node, 'name', '<module>')}() mà thiếu nonlocal"
                )
                break
            parent = parent.cha
    for child_scope in scope_tab.con:
        _inspect_scope(child_scope, file_name, errors_out)


def scan_nonlocal(source_text: str, file_name: str) -> list:
    errors_out = []
    _inspect_scope(_collect_scope(ast.parse(source_text)), file_name, errors_out)
    return errors_out


# Scanner 2: global names that do not exist.
def _walk_symtable(symtab, ten_module, file_name, errors_out):
    if symtab.get_type() != 'module':
        for sym in symtab.get_symbols():
            # is_global and not assigned means the name is only READ as a global. If it is neither in the module
            # scope nor a builtin, running that code raises NameError.
            if sym.is_global() and not sym.is_assigned():
                rel_name = sym.get_name()
                if rel_name not in ten_module and rel_name not in _TEN_SAN:
                    errors_out.append(
                        f"{file_name}: {symtab.get_name()}() dùng tên '{rel_name}' "
                        f'không có ở scope module (quanh dòng {symtab.get_lineno()})'
                    )
    for child_scope in symtab.get_children():
        _walk_symtable(child_scope, ten_module, file_name, errors_out)


def quet_ten_toan_cuc(source_text: str, file_name: str) -> list:
    errors_out = []
    symtab = symtable.symtable(source_text, file_name, 'exec')
    _walk_symtable(symtab, {s.get_name() for s in symtab.get_symbols()}, file_name, errors_out)
    return errors_out


# Part 1, self check of the scanners: each must fire on two code samples that were really broken
# (a missing nonlocal and an unknown global name), and stay quiet on their fixed versions.
_MAU_HONG_NONLOCAL = """
async def _do_turn():
    _ctx_in = 0
    final_text = ""

    async def _consume_codex(prompt):
        nonlocal final_text
        _ctx_in += 5
    await _consume_codex("x")
"""
_MAU_LANH_NONLOCAL = """
async def _do_turn():
    _ctx_in = 0
    final_text = ""

    async def _consume_codex(prompt):
        nonlocal final_text, _ctx_in
        _ctx_in += 5
    await _consume_codex("x")
"""
_MAU_HONG_TEN = """
def luu(x):
    return x


def push_to_chat(x):
    try:
        luu(x)
    except Exception as e:
        print(e, file=sys.stderr)
"""
_MAU_LANH_TEN = """
import sys


def luu(x):
    return x


def push_to_chat(x):
    try:
        luu(x)
    except Exception as e:
        print(e, file=sys.stderr)
"""


# A real false positive (git_brain.py): a module-level comprehension variable was taken as a module
# variable, and every function counting with that same name got reported as missing nonlocal. In
# Python 3 comprehension variables do not leak out, so that report was wrong.
_MAU_COMPREHENSION = """
DS = [str(n) for n in range(3)]
BO = {k: v for k, v in []}

def dem():
    n = 0
    for x in [1, 2]:
        n += x
    return n
"""
record(
    'KHÔNG báo nhầm khi biến chạy comprehension trùng tên biến đếm trong hàm',
    scan_nonlocal(_MAU_COMPREHENSION, 'mau') == [],
)
record(
    'bộ quét TÌM RA lỗi thiếu nonlocal (đúng lỗi cũ)',
    len(scan_nonlocal(_MAU_HONG_NONLOCAL, 'mau')) == 1,
)
record('và IM khi đã khai nonlocal', scan_nonlocal(_MAU_LANH_NONLOCAL, 'mau') == [])
record(
    'bộ quét TÌM RA tên toàn cục không tồn tại',
    any("'sys'" in err_entry for err_entry in quet_ten_toan_cuc(_MAU_HONG_TEN, 'mau')),
)
record('và IM khi tên đã được import', quet_ten_toan_cuc(_MAU_LANH_TEN, 'mau') == [])


# Local names, parameters and loop variables must not be flagged unfairly: a scanner that cries wolf
# gets switched off next time, and then the guard rail is gone for good.
record(
    'không kêu oan biến cục bộ bình thường',
    scan_nonlocal('def f():\n    n = 0\n    for i in [1]:\n        n += i\n    return n', 'm') == []
    and quet_ten_toan_cuc('def f(a, *b, **c):\n    d = a\n    return [d for _ in b] + list(c)', 'm')
    == [],
)


# Part 2: scan the real source.
_code_files = []
for goc in CAY_MA:
    if goc.is_dir():
        _code_files += sorted(
            src_path for src_path in goc.rglob('*.py') if '__pycache__' not in src_path.parts
        )
record('tìm thấy cây mã nguồn để quét', len(_code_files) > 20)

_nonlocal_errors, _name_errors, _syntax_errors = [], [], []
for src_path in _code_files:
    rel_name = str(src_path.relative_to(ROOT))
    try:
        source_text = src_path.read_text(encoding='utf-8')
    except Exception as e:
        _syntax_errors.append(f'{rel_name}: không đọc được ({type(e).__name__})')
        continue
    try:
        _nonlocal_errors += scan_nonlocal(source_text, rel_name)
        _name_errors += quet_ten_toan_cuc(source_text, rel_name)
    except SyntaxError as e:
        _syntax_errors.append(f'{rel_name}: cú pháp hỏng dòng {e.lineno}')

for err_entry in _nonlocal_errors + _name_errors + _syntax_errors:
    print('     -> ' + err_entry)
record('không file nguồn nào hỏng cú pháp', not _syntax_errors)
record('không hàm con nào cộng dồn vào biến hàm cha mà quên nonlocal', not _nonlocal_errors)
record('không hàm nào dùng tên toàn cục không tồn tại', not _name_errors)


# Part 3: pin the two spots that were fixed, so anyone who removes them finds out at once.
_MAIN = (SERVER / 'main.py').read_text(encoding='utf-8')
# The Codex turn lives in _codex_run_once/_codex_final/_turn_lane_codex: none of them may lean on
# nonlocal (other engines' closures still may, so the check is scoped to these functions).
_CODEX_FUNCS = {'_codex_run_once', '_codex_final', '_turn_lane_codex'}
_codex_nodes = [n for n in ast.walk(ast.parse(_MAIN))
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in _CODEX_FUNCS]
record(
    'CANARY: Codex cộng token vào thuộc tính của lượt, không qua biến nonlocal',
    't.tokens_in += int(ev.get("tokens_in", 0) or 0)' in _MAIN
    and len(_codex_nodes) == len(_CODEX_FUNCS)
    and not any(isinstance(sub, ast.Nonlocal) for fn in _codex_nodes for sub in ast.walk(fn)),
)
record(
    'CANARY: main.py import sys ở mức module',
    any(err_entry.strip() == 'import sys' for err_entry in _MAIN.split('\n')[:60]),
)

print(('\nFAILED: ' + ', '.join(_failures)) if _failures else '\nAll passed')
sys.exit(1 if _failures else 0)
