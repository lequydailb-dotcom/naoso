"""Guard: server code never invokes a FastAPI route handler like a normal function.

    python tests/run.py handler_khong_goi_truc_tiep     (offline)

Why this exists: the Telegram code once awaited five handlers directly from six spots
(`await list_agents(brain)`, `await provider_models(provider=pid)`, `await list_brains()`,
`await list_skills(brain)`, `await list_workflows(brain)`). Nothing broke at first, but each
handler's defaults are `fastapi.params.Query` instances rather than strings. Drop one argument and
`brain` becomes a Query object, `_brain_root` hands it to `os.path.isdir(Query)`, and the
resulting TypeError shows up in a Telegram reply, nowhere near the change that caused it.

So every such handler now wraps a PLAIN function (`agents_index`, `workflows_index`,
`skills_index`, `provider_models_index`, `_list_brains_sync`) and internal callers use that.

The check reads the syntax tree of every server module, not only the Telegram one.
"""

import ast
import sys

from _paths import ROOT, SERVER  # noqa: E402,F401  - adds server/ to sys.path (tests/python/_paths.py)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


ROUTE_METHODS = {'get', 'post', 'put', 'delete', 'patch', 'websocket'}
PLAIN_CORES = ('agents_index', 'workflows_index', 'skills_index')


def load_server_modules():
    """Syntax trees for every .py below server/. An older version only scanned main.py and
    routes/, which is how `bench_hotpath.py` calling `main.list_brains()` went unseen."""
    modules = {}
    for source in sorted(SERVER.rglob('*.py')):
        text = source.read_text(encoding='utf-8', errors='replace')
        try:
            modules[source] = ast.parse(text, filename=str(source))
        except SyntaxError:
            pass
    return modules


def is_route_decorator(decorator):
    """True for @app.get(...), @router.post(...) and the like."""
    if isinstance(decorator, ast.Call):
        decorator = decorator.func
    return isinstance(decorator, ast.Attribute) and decorator.attr in ROUTE_METHODS


def declared_handlers(tree):
    """{handler name: line of its def} for one module."""
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(is_route_decorator(d) for d in node.decorator_list):
                found[node.name] = node.lineno
    return found


def describe_bad_call(source, call, registry):
    """A message when `call` hits a route handler, otherwise None."""
    callee = call.func
    if isinstance(callee, ast.Name):
        # Plain name, so it must be a handler of this very module: list_brains()
        local = registry.get(source.stem, {})
        if callee.id in local:
            return (
                f'{source.name}:{call.lineno} gọi {callee.id}() (khai báo dòng {local[callee.id]})'
            )
        return None
    if isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name):
        # module.name(): flagged only if that module really declares a route by that name, so a
        # harmless function with the same name somewhere else does not count.
        owner = callee.value.id
        owner_handlers = registry.get(owner)
        if owner_handlers and callee.attr in owner_handlers:
            return (
                f'{source.name}:{call.lineno} gọi {owner}.{callee.attr}() '
                f'(handler khai báo ở {owner}.py dòng {owner_handlers[callee.attr]})'
            )
    return None


def collect_bad_calls(modules, registry):
    problems = []
    for source, tree in modules.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                message = describe_bad_call(source, node, registry)
                if message:
                    problems.append(message)
    return problems


modules = load_server_modules()
# One table per module on purpose: the `main.` / `skill_router.` prefix is what separates
# `main.list_brains()` (bad) from `skill_router.list_skills()` (an unrelated function that happens
# to share a name). A single merged table would flag the second one as well.
registry = {source.stem: declared_handlers(tree) for source, tree in modules.items()}
handler_count = sum(map(len, registry.values()))
bad_calls = collect_bad_calls(modules, registry)

expect(f'quét được {handler_count} route handler trong {len(modules)} file', handler_count > 100)
detail = ''.join('\n       ' + line for line in bad_calls)
expect('không chỗ nào gọi route handler như hàm thường' + detail, not bad_calls)

# The plain functions have to exist and run with no FastAPI defaults involved.
import main  # noqa: E402

for core_name in PLAIN_CORES + ('_list_brains_sync',):
    expect(
        f'main.{core_name} tồn tại (lõi thuần cho nội bộ dùng)',
        callable(getattr(main, core_name, None)),
    )
expect('main.provider_models_index tồn tại', callable(getattr(main, 'provider_models_index', None)))


def runs_with_plain_string(core_name):
    """Call the core with a bare str: the case that used to crash through a handler."""
    try:
        getattr(main, core_name)('brain')
    except Exception as error:
        print(f'       {core_name} lỗi: {type(error).__name__}: {error}')
        return False
    return True


for core_name in PLAIN_CORES:
    expect(f"{core_name}('brain') chạy được với chuỗi thường", runs_with_plain_string(core_name))

print()
if failed_labels:
    print(f'FAIL {len(failed_labels)} test: ' + ', '.join(failed_labels))
    sys.exit(1)
print('TẤT CẢ PASS')
