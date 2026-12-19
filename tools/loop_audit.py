"""Count the blocking work done straight on the server's event loop (performance stage 3).

Naota serves every page, chat turn, MCP hub call and background job from ONE asyncio event loop.
A blocking call inside an `async def` (a SQLite read or write, a file read or write, a directory
scan, a subprocess, a sleep) freezes every other click until it returns. That is what the owner
felt as "delay mấy giây": the Kanban dispatcher held the loop for up to 1.2 s on a busy SQLite
file.

This walks server/*.py and counts, per module, the calls of those kinds made inside an `async def`
that are NOT handed to a worker thread (`asyncio.to_thread`, `run_in_executor`, `io_offload.run_io`,
`run_in_threadpool`) and not inside a nested function (which is usually what gets handed over). The
count is static, so it over-counts a little (a cheap call that happens to match) and misses calls
hidden behind a helper: a ratchet, not a profiler. The profiler is GET /health/loop
(server/loop_watch.py), on the real machine.

    python tools/loop_audit.py               the count of every module
    python tools/loop_audit.py tasks.py -v   each call site in one module

tests/python/test_loop_blocking_budget.py fails when a module's count RISES above
tests/python/loop_blocking_budget.json; `python tests/python/test_loop_blocking_budget.py --update`
records a lower one."""

import ast
import re
import sys
from contextlib import suppress
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent / 'server'

# What counts as blocking: storage (SQLite via the stores), files, folder scans, processes, sleeps.
_BLOCKING_PARTS = (
    r'(^|\.)(get_store|store|_store|_db)\.',
    r'(^|\.)(get_store)$',
    r'\.execute(many|script)?$',
    r'(^|\.)(read_text|write_text|read_bytes|write_bytes)$',
    r'^open$',
    r'^json\.(load|dump)$',
    r'(^|\.)(_read_md|_write_md|_atomic_write_text|_atomic_write)$',
    r'(^|\.)(glob|rglob|iterdir)$',
    r'^os\.(walk|listdir|scandir)$',
    r'^shutil\.',
    r'^subprocess\.',
    r'(^|\.)time\.sleep$',
)
BLOCKING = re.compile('|'.join(_BLOCKING_PARTS))
HANDED_OVER = ('to_thread', 'run_in_executor', 'run_io', 'run_in_threadpool')

# Bodies that run elsewhere or later, so their calls are not this coroutine's.
_OWN_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def blocking_calls(fn: ast.AsyncFunctionDef) -> list:
    """(line, call) for each blocking call made directly in the body of `fn`."""
    hits: list = []

    def scheduled(parent, offloaded: bool) -> list:
        # Children to look at next, in reverse so the stack pops them in source order. Nested
        # scopes are left out: they run on their own schedule.
        kept = [(child, offloaded) for child in ast.iter_child_nodes(parent)]
        return [entry for entry in reversed(kept) if not isinstance(entry[0], _OWN_SCOPES)]

    pending = scheduled(fn, False)
    while pending:
        node, offloaded = pending.pop()
        inside_handoff = offloaded
        if isinstance(node, ast.Call):
            callee = ast.unparse(node.func)
            if any(marker in callee for marker in HANDED_OVER):
                inside_handoff = True
            elif not offloaded and BLOCKING.search(callee):
                hits.append((node.lineno, callee))
        pending.extend(scheduled(node, inside_handoff))
    return hits


def _parsed(source_file: Path):
    """The module's syntax tree, or None for a file that does not parse or decode."""
    tree = None
    with suppress(SyntaxError, UnicodeDecodeError):
        tree = ast.parse(source_file.read_text(encoding='utf-8'))
    return tree


def audit(server_dir: Path = SERVER) -> dict:
    """{module file name: [(line, function, call), ...]} for each module that has any."""
    report: dict = {}
    modules = (path for path in sorted(server_dir.rglob('*.py')) if '__pycache__' not in path.parts)
    for module in modules:
        tree = _parsed(module)
        name = module.relative_to(server_dir).as_posix()
        everything = ast.walk(tree) if tree is not None else ()
        coroutines = (node for node in everything if isinstance(node, ast.AsyncFunctionDef))
        for coroutine in coroutines:
            for line, call in blocking_calls(coroutine):
                report.setdefault(name, []).append((line, coroutine.name, call))
    return report


def counts(found: dict) -> dict:
    return {module: len(sites) for module, sites in sorted(found.items())}


def main(argv) -> int:
    report = audit()
    wanted = [arg for arg in argv if not arg.startswith('-')]
    detailed = '-v' in argv
    grand_total = 0
    busiest_first = sorted(report.items(), key=lambda item: -len(item[1]))
    shown = [(module, sites) for module, sites in busiest_first if not wanted or module in wanted]
    for module, sites in shown:
        grand_total += len(sites)
        print(f'{len(sites):5d}  {module}')
        for line, function, call in sites if detailed else ():
            print(f'         {module}:{line} {function}: {call}')
    print(f'{grand_total:5d}  total')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
