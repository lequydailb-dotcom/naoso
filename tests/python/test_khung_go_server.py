"""What the new composer needs from the server: the Fast mode switch, and turning a file that is
already in the brain into its absolute path.

python tests/run.py khung_go_server
"""

import _paths  # noqa: F401  (puts server/ on sys.path before the server imports below)
import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-khunggo-')
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import config as cfgmod  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


# With a brand-new STATE_DIR there is no account yet, so requests need no login (as in
# test_messenger).
client = TestClient(main.app, base_url='http://localhost')


def post_fast(value):
    form = {'section': 'model', 'data': json.dumps({'fast': value})}
    return client.post('/settings', data=form)


def stored_fast():
    return cfgmod.read_settings()['model']['fast']


def resolve(path):
    return client.get('/files/resolve', params={'brain': 'brain', 'path': path})


# --- Part 1: Fast mode ---
model_section = cfgmod.read_settings().get('model')
check('fast is off by default', (model_section or {}).get('fast') is False, model_section)
saved = post_fast(True)
check(
    'POST /settings saves fast=true',
    saved.status_code == 200 and stored_fast() is True,
    saved.text,
)
post_fast('yes')
check('a non-boolean value is read as false', stored_fast() is False)

# --- Part 2: /files/resolve ---
# _brain_root is the REAL brain of this checkout, so everything happens in a folder with a random
# name that is removed again no matter how the checks end.
scratch = Path(main._brain_root('brain')) / f'_test-khung-go-{uuid.uuid4().hex[:8]}'
scratch.mkdir(parents=True, exist_ok=True)
outside_dir = Path(tempfile.mkdtemp(prefix='outside-'))
try:
    report_file = scratch / 'bao-cao.md'
    report_file.write_text('doanh thu', encoding='utf-8')
    files_root = Path(main._files_root('brain')).resolve()

    def inside_brain(path):
        return path.relative_to(files_root).as_posix()

    response = resolve(inside_brain(report_file.resolve()))
    found = response.json()
    check(
        'resolve returns the absolute path inside the brain',
        response.status_code == 200
        and found.get('ok')
        and Path(found['path']) == report_file.resolve()
        and found['name'] == 'bao-cao.md'
        and found['kind'] == 'file',
        found,
    )
    # A path climbing out of the brain, an absolute path, an empty one, and a missing file.
    rejected_paths = (
        '../../etc/passwd',
        str(report_file.resolve()),
        '',
        inside_brain(scratch) + '/missing.md',
    )
    for bad_path in rejected_paths:
        response = resolve(bad_path)
        check(
            f'resolve rejects {bad_path!r}',
            response.status_code == 400 and response.json().get('ok') is False,
            response.text,
        )
    outside_file = outside_dir / 'x.txt'
    outside_file.write_text('x', encoding='utf-8')
    link = scratch / 'link-out.txt'
    try:
        link.symlink_to(outside_file)
    except OSError:
        print('skip symlink (this machine cannot create symlinks)')
    else:
        response = resolve(inside_brain(link))
        check(
            'resolve rejects a symlink pointing outside the brain',
            response.status_code == 400,
            response.text,
        )
finally:
    shutil.rmtree(scratch, ignore_errors=True)
    shutil.rmtree(outside_dir, ignore_errors=True)

if failures:
    print('\nFAIL - test_khung_go_server: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_khung_go_server: all pass')
