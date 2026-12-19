"""The Docker image must carry ready-made bytecode for server/.

Inside the image PYTHONDONTWRITEBYTECODE=1 is set and /app is read-only, so the live server can
never save a .pyc. Without compiling during the build, every start compiled all of server/ from
scratch: on a 2 vCPU box `import main` took 20.4 s from source versus 7.2 s from bytecode, which
is roughly 13 seconds of dead dashboard after each restart or update.

What must hold:
  - the Dockerfile compiles server/ once the source is copied and before switching to the
    unprivileged user;
  - `python -m compileall` still writes .pyc files when PYTHONDONTWRITEBYTECODE=1 (the step
    depends on this);
  - an import under PYTHONDONTWRITEBYTECODE=1 then uses that .pyc rather than the source.

Run with: python tests/run.py image_bytecode
"""

from _paths import ROOT  # noqa: E402,F401  (also redirects the temp dir to a private folder)
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


def dockerfile_without_comments():
    """Dockerfile text minus comment lines, so a step merely described in a comment is not found."""
    raw_lines = (ROOT / 'Dockerfile').read_text(encoding='utf-8').splitlines()
    return '\n'.join(line for line in raw_lines if not line.lstrip().startswith('#'))


def first_match(pattern, text):
    return re.search(pattern, text, re.M)


dockerfile = dockerfile_without_comments()
compile_step = first_match(r'^RUN\s+python\s+-m\s+compileall\b[^\n]*\bserver\b', dockerfile)
copy_step = first_match(r'^COPY \. \.$', dockerfile)
user_step = first_match(r'^USER\s+naota\b', dockerfile)

check('the Dockerfile has a `RUN python -m compileall ... server` step', bool(compile_step))
check(
    'compiling happens after the source is copied',
    bool(compile_step and copy_step and copy_step.start() < compile_step.start()),
)
check(
    'compiling happens before the switch to the unprivileged user (root owns /app)',
    bool(compile_step and user_step and compile_step.start() < user_step.start()),
)
check(
    'the image still forbids the live server from writing bytecode (the build is the only source)',
    'PYTHONDONTWRITEBYTECODE=1' in dockerfile,
)

# Now prove the assumption behind the step on a disposable package.
scratch = Path(tempfile.mkdtemp(prefix='naota-image-bytecode-'))
package = scratch / 'server'
package.mkdir()
module_file = package / 'sample_module.py'
module_file.write_text('VALUE = 41 + 1\n', encoding='utf-8')

no_bytecode_env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
no_bytecode_env.pop('PYTHONPYCACHEPREFIX', None)


def run_python(args, cwd):
    return subprocess.run(
        [sys.executable, *args], cwd=str(cwd), env=no_bytecode_env, capture_output=True, text=True
    )


compile_run = run_python(['-m', 'compileall', '-q', 'server'], scratch)
cache_dir = package / '__pycache__'
pyc_files = list(cache_dir.glob('sample_module.*.pyc')) if cache_dir.is_dir() else []
check('compileall finishes with exit code 0', compile_run.returncode == 0)
check('compileall writes the .pyc despite PYTHONDONTWRITEBYTECODE=1', len(pyc_files) == 1)

# Break the source while keeping its size and mtime, so the .pyc stays valid and is the only
# thing that can still produce the right value.
original_stat = module_file.stat()
size = original_stat.st_size
module_file.write_text('VALUE = (broken\n'.ljust(size, '#')[:size], encoding='utf-8')
os.utime(module_file, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

import_run = run_python(['-c', 'import sample_module; print(sample_module.VALUE)'], package)
printed = import_run.stdout.strip()
check(
    f'an import under PYTHONDONTWRITEBYTECODE=1 uses the compiled file ({printed!r})',
    import_run.returncode == 0 and printed == '42',
)

print()
if failed_checks:
    print(f'FAIL {len(failed_checks)}: ' + ', '.join(failed_checks))
    sys.exit(1)
print('ALL PASS')
