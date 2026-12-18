"""Server side of the new composer: the Fast mode setting, and resolving a file already in the
brain to its absolute path.

python tests/run.py khung_go_server
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import shutil
import uuid
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-khunggo-')
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import config as cfgmod  # noqa: E402

fails = []


def check(label, passed, detail=''):
    note = ('  [' + str(detail) + ']') if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        fails.append(label)


# A fresh STATE_DIR has no account yet, so no login is needed (same as test_messenger).
client = TestClient(main.app, base_url='http://localhost')


def save_model_setting(value):
    return client.post('/settings', data={'section': 'model', 'data': json.dumps({'fast': value})})


def fast_setting():
    return cfgmod.read_settings()['model']['fast']


def resolve(path):
    return client.get('/files/resolve', params={'brain': 'brain', 'path': path})


# == 1. Fast mode ==
settings = cfgmod.read_settings()
model_settings = settings.get('model') or {}
check('fast is off by default', model_settings.get('fast') is False, settings.get('model'))
saved = save_model_setting(True)
check(
    'POST /settings saves fast=true',
    saved.status_code == 200 and fast_setting() is True,
    saved.text,
)
save_model_setting('yes')
check('a non-boolean value is read as false', fast_setting() is False)

# == 2. /files/resolve ==
# _brain_root points at the REAL brain of this checkout, so work in a randomly named folder and
# always remove it afterwards.
scratch = Path(main._brain_root('brain')) / ('_test-khung-go-' + uuid.uuid4().hex[:8])
scratch.mkdir(parents=True, exist_ok=True)
outside_dir = Path(tempfile.mkdtemp(prefix='outside-'))
try:
    report = scratch / 'bao-cao.md'
    report.write_text('doanh thu', encoding='utf-8')
    files_root = Path(main._files_root('brain')).resolve()

    def relative(path):
        return path.relative_to(files_root).as_posix()

    response = resolve(relative(report.resolve()))
    body = response.json()
    check(
        'resolve returns the absolute path inside the brain',
        response.status_code == 200
        and body.get('ok')
        and Path(body['path']) == report.resolve()
        and body['name'] == 'bao-cao.md'
        and body['kind'] == 'file',
        body,
    )
    # Escaping the brain, an absolute path, nothing, and a file that does not exist.
    for bad in ('../../etc/passwd', str(report.resolve()), '', relative(scratch) + '/missing.md'):
        response = resolve(bad)
        check(
            f'resolve rejects {bad!r}',
            response.status_code == 400 and response.json().get('ok') is False,
            response.text,
        )
    outside_file = outside_dir / 'x.txt'
    outside_file.write_text('x', encoding='utf-8')
    try:
        link = scratch / 'link-out.txt'
        link.symlink_to(outside_file)
        response = resolve(relative(link))
        check(
            'resolve rejects a symlink pointing outside the brain',
            response.status_code == 400,
            response.text,
        )
    except OSError:
        print('skip symlink (this machine cannot create symlinks)')
finally:
    shutil.rmtree(scratch, ignore_errors=True)
    shutil.rmtree(outside_dir, ignore_errors=True)

if fails:
    print('\nFAIL - test_khung_go_server: ' + ', '.join(fails))
    sys.exit(1)
print('\nOK - test_khung_go_server: all pass')
