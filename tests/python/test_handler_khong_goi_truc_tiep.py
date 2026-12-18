"""No internal code may call a route handler as if it were an ordinary Python function.

    python tests/run.py handler_khong_goi_truc_tiep     (no network)

Background: the Telegram block called five handlers directly, in six places
(`await list_agents(brain)`, `await provider_models(provider=pid)`, `await list_brains()`,
`await list_skills(brain)`, `await list_workflows(brain)`). It worked, so nobody noticed, but it
was a time bomb: a handler's default arguments are `fastapi.params.Query` OBJECTS, not strings.
The day someone left an argument out, `brain` would arrive as a Query object, `_brain_root`
would pass it to `os.path.isdir(Query)`, and the TypeError would surface in Telegram, far away
from the edit that caused it.

The fix: each handler is now a thin HTTP shell around a PLAIN function (`agents_index`,
`workflows_index`, `skills_index`, `provider_models_index`, `_list_brains_sync`), and internal
code calls the plain function.

The scan works on the AST, so it catches every module, not only the Telegram one.
"""

import ast
import sys

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


HTTP_VERBS = {'get', 'post', 'put', 'delete', 'patch', 'websocket'}
PLAIN_CORES = ('agents_index', 'workflows_index', 'skills_index')


def parse(path):
    return ast.parse(path.read_text(encoding='utf-8', errors='replace'), filename=str(path))


def route_handlers(tree):
    """Map each route handler defined in a module to the line it is declared on."""
    handlers = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            # Matches @app.get(...) and @router.get(...) alike.
            if isinstance(target, ast.Attribute) and target.attr in HTTP_VERBS:
                handlers[node.name] = node.lineno
    return handlers


def parse_server_tree():
    """Every .py under server/, not just main.py and routes/: the earlier version looked at only
    those two, and `bench_hotpath.py` calling `main.list_brains()` slipped through."""
    trees = {}
    for path in sorted(SERVER.rglob('*.py')):
        try:
            trees[path] = parse(path)
        except SyntaxError:
            pass
    return trees


def find_direct_calls(trees, handlers_by_module):
    """List every call site that invokes a route handler directly."""
    violations = []
    for path, tree in trees.items():
        own_handlers = handlers_by_module.get(path.stem, {})
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee = node.func
            if isinstance(callee, ast.Name):
                # A bare call inside the same module: list_brains()
                if callee.id in own_handlers:
                    violations.append(
                        f'{path.name}:{node.lineno} gọi {callee.id}() '
                        f'(khai báo dòng {own_handlers[callee.id]})'
                    )
            elif isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name):
                # Through another module: main.list_brains(). It only counts when THAT module
                # really declares a handler of that name, so a same-named plain function in a
                # module without routes is left alone.
                module = callee.value.id
                other_handlers = handlers_by_module.get(module)
                if other_handlers and callee.attr in other_handlers:
                    violations.append(
                        f'{path.name}:{node.lineno} gọi {module}.{callee.attr}() '
                        f'(handler khai báo ở {module}.py dòng {other_handlers[callee.attr]})'
                    )
    return violations


trees = parse_server_tree()
# Handlers are kept PER MODULE, not in one pool: only the `main.` or `skill_router.` prefix tells
# `main.list_brains()` (a violation) apart from `skill_router.list_skills()` (a different,
# perfectly fine function that shares a name). One pool would raise false alarms everywhere.
handlers_by_module = {path.stem: route_handlers(tree) for path, tree in trees.items()}
handler_total = sum(len(handlers) for handlers in handlers_by_module.values())
violations = find_direct_calls(trees, handlers_by_module)

expect(f'quét được {handler_total} route handler trong {len(trees)} file', handler_total > 100)
violation_lines = '\n       ' + '\n       '.join(violations) if violations else ''
expect('không chỗ nào gọi route handler như hàm thường' + violation_lines, not violations)

# The plain cores must exist and work WITHOUT any FastAPI-style argument.
import main  # noqa: E402

for label in (*PLAIN_CORES, '_list_brains_sync'):
    expect(
        f'main.{label} tồn tại (lõi thuần cho nội bộ dùng)', callable(getattr(main, label, None))
    )
expect('main.provider_models_index tồn tại', callable(getattr(main, 'provider_models_index', None)))

# Call them for real with a plain string: exactly what used to blow up when a handler was called
# with an argument missing.
for label in PLAIN_CORES:
    try:
        getattr(main, label)('brain')
        worked = True
    except Exception as error:
        worked = False
        print(f'       {label} lỗi: {type(error).__name__}: {error}')
    expect(f"{label}('brain') chạy được với chuỗi thường", worked)

print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
