"""Startup stays light: libraries of optional features are NOT loaded by `import main`.

    python tests/run.py khoi_dong_nhe     (no network)

Background: `import edge_tts` once sat at the top of main.py although text to speech is optional
and most sessions never touch it. `python -X importtime` put it at 944 ms of the 2,263 ms main
took to load (41%), and it dragged the aiohttp chain (212 ms) onto the startup path too. On a VPS
slow startup eats directly into the health check window of a deploy.

The file exists because this kind of slip returns easily: someone adds `import <heavy lib>` at
the top for convenience, nobody notices, and the app gets a little slower each time with no
signal. `jsonschema` (~50 ms) later joined the list of lazily loaded libraries.

The old timing ratio at the end (main against fastapi) became a list of the outside packages
`import main` may load: same goal, but it cannot fail at random on a busy machine. See
STARTUP_PACKAGES.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-khoidong-'))
HERE = str(SERVER)
sys.path.insert(0, HERE)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_fails = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _fails.append(label)


# Libraries that serve only an OPTIONAL feature, so they must load lazily. Add a new heavy one
# here as soon as it is spotted. This is the MAIN fence of the file: deterministic, quiet, and it
# names the offending library. STARTUP_PACKAGES further down catches a heavy library nobody has
# listed here yet.
MUST_LOAD_LAZILY = {
    'edge_tts': 'TTS (giọng đọc) - 944ms, kéo theo cả aiohttp',
    'aiohttp': 'chỉ đi kèm edge_tts, không code nào của Naota dùng trực tiếp',
    # ~50 ms, used by two capability_executor functions and one readonly_orchestrator
    # function, all three running only when a capability lease is issued or checked.
    'jsonschema': 'kiểm schema capability lease - ~50ms, chỉ dùng khi có lease',
    # ws_compat patches uvicorn only once uvicorn is really loaded (~40 ms); webpush loads
    # cryptography only to sign or encrypt (~20 ms). The old ratio had hit its 4.0 ceiling on
    # main alone.
    'uvicorn': 'chỉ cần khi chạy server; mọi đường khởi động đã nạp nó trước hoặc tự nạp sau',
    'cryptography': 'chỉ webpush ký VAPID và mã hoá tin đẩy, lúc thật sự gửi',
}

# Files that must have no column 0 import of the library. main.py by default; a library that
# used to live in another file names that file, or the fence would guard the wrong place.
FILES_WITHOUT_TOP_IMPORT = {
    'jsonschema': ('capability_executor.py', 'readonly_orchestrator.py'),
    'uvicorn': ('main.py', 'ws_compat.py'),
    'cryptography': ('main.py', 'webpush.py'),
}

import main  # noqa: E402,F401

for library, reason in MUST_LOAD_LAZILY.items():
    check(f"'{library}' KHÔNG nạp lúc import main ({reason})", library not in sys.modules)

# == Lazy loading must really load later, not just postpone the error to the first click ==
# main.tts_voices() is deliberately NOT called: it reaches Microsoft's voice service over the
# network and this test must run offline. Two separate facts are checked instead: (a) the
# library imports when needed, (b) both users import it locally, so it will load at run time.
try:
    import edge_tts  # noqa: E402,F401

    edge_tts_loads = True
except Exception as exc:
    edge_tts_loads = False
    print(f'     (nạp edge_tts lỗi: {type(exc).__name__}: {exc})')
check('edge_tts vẫn nạp được khi cần (không phải chỉ hoãn lỗi sang lúc dùng)', edge_tts_loads)

import inspect  # noqa: E402

for function_name in ('_tts_edge', 'tts_voices'):
    function = getattr(main, function_name, None)
    source = inspect.getsource(function) if function else ''
    check(f'{function_name}() có lệnh import edge_tts cục bộ', 'import edge_tts' in source)

# == jsonschema too, with one stricter rule than edge_tts ==
try:
    import jsonschema  # noqa: E402,F401

    check('jsonschema vẫn nạp được khi cần', True)
except Exception as exc:
    check(f'jsonschema vẫn nạp được khi cần (lỗi: {type(exc).__name__}: {exc})', False)

import capability_executor  # noqa: E402
import readonly_orchestrator  # noqa: E402

# The three users must import jsonschema LOCALLY and OUTSIDE their try block. All three catch
# errors and answer "invalid schema" (readonly_orchestrator even catches `except Exception`), so
# an import inside the try would turn a missing jsonschema into "bad schema": the fence would
# look checked without checking anything, and nothing would be logged. Outside the try the
# ImportError surfaces, just as it did when the import sat at the top of the file.
JSONSCHEMA_USERS = (
    (capability_executor.CapabilityExecutor, 'issue_lease'),
    (capability_executor.CapabilityExecutor, '_validate'),
    (readonly_orchestrator.ReadonlyOrchestrator, '_planner_round'),
)
for owner, method in JSONSCHEMA_USERS:
    source = inspect.getsource(getattr(owner, method))
    imports_locally = 'from jsonschema import' in source
    check(f'{owner.__name__}.{method}() có lệnh import jsonschema cục bộ', imports_locally)
    if imports_locally:
        try_at = source.index('try:') if 'try:' in source else len(source)
        check(
            f'{owner.__name__}.{method}(): lệnh import nằm TRƯỚC khối try '
            "(trong try thì cài thiếu jsonschema hoá thành 'schema sai')",
            source.index('from jsonschema import') < try_at,
        )

# == Which outside libraries `import main` may load (this replaced the timing ratio) ==
# This was once a TIMING check: "import main costs at most N times import fastapi". It caught a
# heavy library slipping onto the startup path before anyone had listed it above. But main.py
# legitimately grows with every route (FastAPI spends about 3 ms building each), so the ceiling
# went 4.0 -> 4.5 -> 5.0, and then main itself measured 4.72-5.10 on one machine: PRs turned red
# at random and had to be rerun by hand. The rule was to fix the check rather than raise the
# number a third time. Same goal without a clock: import main in a fresh interpreter and list
# the TOP LEVEL packages it pulls from site-packages. That set does not depend on machine speed
# or load, so it never fails at random, and a new library on the startup path is NAMED in the
# failure. A heavy library always arrives as a new top level name (edge_tts, aiohttp, pandas...),
# which is exactly what the ratio was meant to catch. Growth in Naota's own code (server/) and
# in the standard library is not counted; that was the legitimate growth the ratio kept tripping
# on. Adding a package here is a decision: explain why the server needs it at startup. If it
# only serves an optional feature, import it inside the function and list it above instead.
STARTUP_PACKAGES = {
    'fastapi',
    'starlette',
    'pydantic',
    'pydantic_core',
    'annotated_types',
    'annotated_doc',
    'typing_extensions',
    'typing_inspection',
    'anyio',
    'sniffio',
    'python_multipart',
    'httpx',
    'httpcore',
    'h11',
    'idna',
    'certifi',
    'dotenv',
    'yaml',
}
# Present only when the machine has them installed: httpx's __init__ imports its command line
# module, which pulls these in if they exist (pip-audit on a dev machine brings rich, uvicorn
# brings click). Allowed, never required.
STARTUP_PACKAGES_OPTIONAL = {'click', 'pygments', 'rich', 'markdown_it', 'mdurl'}

PROBE_PREFIX = 'NAOTA-PROBE '
_PROBE = r"""
import json, os, sys, sysconfig
before = set(sys.modules)
import main
roots = {os.path.realpath(sysconfig.get_paths()[k]) for k in ("purelib", "platlib")}
tops = set()
for name, mod in list(sys.modules.items()):
    if name in before:
        continue
    f = os.path.realpath(getattr(mod, "__file__", None) or "") if getattr(mod, "__file__", None) else ""
    if f and (any(f.startswith(r + os.sep) for r in roots) or "site-packages" in f or "dist-packages" in f):
        tops.add(name.split(".")[0])
print("NAOTA-PROBE " + json.dumps(sorted(tops)))
"""


def startup_packages():
    """Top level site-packages names a fresh `import main` loads; None if the probe failed."""
    import json

    probe = subprocess.run([sys.executable, '-c', _PROBE], cwd=HERE, capture_output=True, text=True)
    report = next((line for line in probe.stdout.splitlines() if line.startswith(PROBE_PREFIX)), '')
    if not report:
        last_error = (probe.stderr.strip().splitlines() or ['no output'])[-1]
        print('     (probe failed: ' + last_error + ')')
        return None
    return set(json.loads(report[len(PROBE_PREFIX) :]))


loaded = startup_packages()
check('probe ran `import main` in a fresh interpreter', loaded is not None)
if loaded is not None:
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

# == Nobody quietly puts a module level import back ==
for library in MUST_LOAD_LAZILY:
    for file_name in FILES_WITHOUT_TOP_IMPORT.get(library, ('main.py',)):
        source = Path(HERE, file_name).read_text(encoding='utf-8', errors='replace')
        top_imports = [
            line
            for line in source.split('\n')
            if line.startswith(f'import {library}') or line.startswith(f'from {library} ')
        ]
        check(f"{file_name} không có 'import {library}' ở mức module", not top_imports)

print()
if _fails:
    print(f'FAIL {len(_fails)} test: ' + ', '.join(_fails))
    sys.exit(1)
print('TẤT CẢ PASS')
