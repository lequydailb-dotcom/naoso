"""Keep startup light: `import main` must NOT load the libraries of optional features.

Run with `python tests/run.py khoi_dong_nhe` (offline).

Background: main.py once had `import edge_tts` at the top, although text to speech is optional
and most sessions never use it. `python -X importtime` charged it 944 ms of the 2,263 ms main
needed to load (41%), and it pulled the aiohttp chain (212 ms) onto the startup path as well.
On a VPS a slow start eats straight into a deploy's health check window.

This slip comes back easily: someone puts `import <heavy lib>` at the top because it is handy,
nobody notices, and each time the app gets a bit slower without any signal. `jsonschema`
(about 50 ms) later joined the libraries that load lazily.

The timing ratio that used to close this file (main against fastapi) is now a list of the
outside packages `import main` may load: the same goal, but it cannot fail at random on a busy
machine. See STARTUP_PACKAGES.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path, see _paths.py)
import inspect
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-khoidong-'))
SERVER_DIR = str(SERVER)
sys.path.insert(0, SERVER_DIR)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


# Libraries that only serve an OPTIONAL feature and therefore must load lazily. Add a new heavy
# one here as soon as it turns up. This is the main guard of the file: deterministic, quiet,
# and it names the culprit. STARTUP_PACKAGES below catches a heavy library not listed here yet.
MUST_LOAD_LAZILY = {
    'edge_tts': 'TTS (giọng đọc) - 944ms, kéo theo cả aiohttp',
    'aiohttp': 'chỉ đi kèm edge_tts, không code nào của Naota dùng trực tiếp',
    # About 50 ms; used by two capability_executor functions and one in readonly_orchestrator,
    # all of which run only when a capability lease is issued or checked.
    'jsonschema': 'kiểm schema capability lease - ~50ms, chỉ dùng khi có lease',
    # ws_compat patches uvicorn only once uvicorn is really loaded (about 40 ms); webpush loads
    # cryptography only to sign or encrypt (about 20 ms). The old ratio had reached its 4.0
    # ceiling on main alone.
    'uvicorn': 'chỉ cần khi chạy server; mọi đường khởi động đã nạp nó trước hoặc tự nạp sau',
    'cryptography': 'chỉ webpush ký VAPID và mã hoá tin đẩy, lúc thật sự gửi',
}

# Files that must not import the library at column 0. main.py unless stated: a library that
# used to live in another file names that file, or the guard would watch the wrong place.
FILES_WITHOUT_TOP_IMPORT = {
    'jsonschema': ('capability_executor.py', 'readonly_orchestrator.py'),
    'uvicorn': ('main.py', 'ws_compat.py'),
    'cryptography': ('main.py', 'webpush.py'),
}

# Outside packages `import main` is allowed to load, grouped by what pulls them in. This took
# over from a TIMING check ("import main costs at most N times import fastapi"), which caught a
# heavy library sneaking onto the startup path before anyone had listed it above. But main.py
# rightly grows with every route (FastAPI spends about 3 ms building each), so the ceiling went
# 4.0, 4.5, 5.0, and then main alone measured 4.72 to 5.10 on one machine: PRs went red at random
# and had to be rerun by hand. The decision was to fix the check rather than raise the number
# again. The same goal without a clock: import main in a fresh interpreter and list the TOP
# LEVEL packages it takes from site-packages. That set does not depend on how fast or busy the
# machine is, so it never fails at random, and a new library on the startup path is NAMED in
# the failure. A heavy library always shows up as a new top level name (edge_tts, aiohttp,
# pandas...), which is what the ratio was for. Growth in Naota's own code (server/) and in the
# standard library is not counted; that was the healthy growth the ratio kept tripping over.
# Adding a package here is a decision: say why the server needs it at startup. If it only
# serves an optional feature, import it inside the function and list it above instead.
STARTUP_PACKAGE_GROUPS = {
    'web framework': ('fastapi', 'starlette', 'python_multipart'),
    'models': ('pydantic', 'pydantic_core', 'annotated_types', 'annotated_doc'),
    'typing helpers': ('typing_extensions', 'typing_inspection'),
    'async runtime': ('anyio', 'sniffio'),
    'http client': ('httpx', 'httpcore', 'h11', 'idna', 'certifi'),
    'config files': ('dotenv', 'yaml'),
}
STARTUP_PACKAGES = {name for group in STARTUP_PACKAGE_GROUPS.values() for name in group}
# Only there when installed: httpx's __init__ imports its command line module, which pulls these
# in when present (pip-audit on a dev machine brings rich, uvicorn brings click). Allowed, never
# required.
STARTUP_PACKAGES_OPTIONAL = {'click', 'pygments', 'rich', 'markdown_it', 'mdurl'}

PROBE_PREFIX = 'NAOTA-PROBE '
# Runs in a fresh interpreter: import main, then print the top level names of every newly
# loaded module whose file lives in site-packages (or dist-packages).
PROBE_SCRIPT = r"""
import json
import os
import sys
import sysconfig

loaded_before = set(sys.modules)
import main

site_dirs = [os.path.realpath(sysconfig.get_paths()[key]) for key in ("purelib", "platlib")]


def in_site_packages(path):
    if not path:
        return False
    real = os.path.realpath(path)
    if any(real.startswith(folder + os.sep) for folder in site_dirs):
        return True
    return "site-packages" in real or "dist-packages" in real


packages = set()
for name, module in list(sys.modules.items()):
    if name not in loaded_before and in_site_packages(getattr(module, "__file__", None)):
        packages.add(name.split(".")[0])
print("NAOTA-PROBE " + json.dumps(sorted(packages)))
"""


def startup_packages():
    """Top level site-packages names that a fresh `import main` loads; None if the probe failed."""
    probe = subprocess.run(
        [sys.executable, '-c', PROBE_SCRIPT], cwd=SERVER_DIR, capture_output=True, text=True
    )
    report = next((line for line in probe.stdout.splitlines() if line.startswith(PROBE_PREFIX)), '')
    if not report:
        last_error = (probe.stderr.strip().splitlines() or ['no output'])[-1]
        print('     (probe failed: ' + last_error + ')')
        return None
    return set(json.loads(report[len(PROBE_PREFIX) :]))


def lazy_libraries_stay_unloaded():
    import main  # noqa: F401

    for library, reason in MUST_LOAD_LAZILY.items():
        check(f"'{library}' KHÔNG nạp lúc import main ({reason})", library not in sys.modules)
    return main


def edge_tts_still_loads_when_needed(main):
    # Lazy must mean "later", not "the error moves to the first click". main.tts_voices() is
    # NOT called on purpose: it reaches Microsoft's voice service and this test is offline.
    # Two separate facts instead: the library imports when asked, and both callers import it
    # locally, so it will be there at run time.
    try:
        import edge_tts  # noqa: F401

        importable = True
    except Exception as exc:
        importable = False
        print(f'     (nạp edge_tts lỗi: {type(exc).__name__}: {exc})')
    check('edge_tts vẫn nạp được khi cần (không phải chỉ hoãn lỗi sang lúc dùng)', importable)
    for function_name in ('_tts_edge', 'tts_voices'):
        function = getattr(main, function_name, None)
        source = inspect.getsource(function) if function else ''
        check(f'{function_name}() có lệnh import edge_tts cục bộ', 'import edge_tts' in source)


def jsonschema_imported_outside_try():
    try:
        import jsonschema  # noqa: F401

        check('jsonschema vẫn nạp được khi cần', True)
    except Exception as exc:
        check(f'jsonschema vẫn nạp được khi cần (lỗi: {type(exc).__name__}: {exc})', False)

    import capability_executor
    import readonly_orchestrator

    # Each of the three callers must import jsonschema LOCALLY and BEFORE its try block. They
    # all catch errors and answer "invalid schema" (readonly_orchestrator even catches
    # `except Exception`), so an import inside the try would turn a missing jsonschema into
    # "bad schema": the guard would seem to check while checking nothing, and nothing would be
    # logged. Before the try, the ImportError surfaces as it did with a top of file import.
    callers = (
        (capability_executor.CapabilityExecutor, 'issue_lease'),
        (capability_executor.CapabilityExecutor, '_validate'),
        (readonly_orchestrator.ReadonlyOrchestrator, '_planner_round'),
    )
    for owner, method in callers:
        label = f'{owner.__name__}.{method}()'
        source = inspect.getsource(getattr(owner, method))
        imports_locally = 'from jsonschema import' in source
        check(f'{label} có lệnh import jsonschema cục bộ', imports_locally)
        if not imports_locally:
            continue
        try_position = source.index('try:') if 'try:' in source else len(source)
        check(
            f'{label}: lệnh import nằm TRƯỚC khối try '
            "(trong try thì cài thiếu jsonschema hoá thành 'schema sai')",
            source.index('from jsonschema import') < try_position,
        )


def startup_package_list():
    loaded = startup_packages()
    check('probe ran `import main` in a fresh interpreter', loaded is not None)
    if loaded is None:
        return
    print('     (loaded at startup: ' + ', '.join(sorted(loaded)) + ')')
    allowed = STARTUP_PACKAGES | STARTUP_PACKAGES_OPTIONAL
    unexpected = sorted(loaded - allowed)
    newcomers = ' (new: ' + ', '.join(unexpected) + ')' if unexpected else ''
    check(
        'import main loads no outside library beyond STARTUP_PACKAGES' + newcomers, not unexpected
    )
    check(
        'probe sees fastapi and pydantic (it really reads site-packages)',
        {'fastapi', 'pydantic'} <= loaded,
    )
    for library in MUST_LOAD_LAZILY:
        check(f"'{library}' is not in the allowed startup list", library not in allowed)


def no_module_level_import_creeps_back():
    for library in MUST_LOAD_LAZILY:
        for file_name in FILES_WITHOUT_TOP_IMPORT.get(library, ('main.py',)):
            text = Path(SERVER_DIR, file_name).read_text(encoding='utf-8', errors='replace')
            offending = [
                line
                for line in text.split('\n')
                if line.startswith(f'import {library}') or line.startswith(f'from {library} ')
            ]
            check(f"{file_name} không có 'import {library}' ở mức module", not offending)


main_module = lazy_libraries_stay_unloaded()
edge_tts_still_loads_when_needed(main_module)
jsonschema_imported_outside_try()
startup_package_list()
no_module_level_import_creeps_back()

print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
