"""Links to files outside the brain open in the owner's own app, and only from this machine.

Run alone:  python tests/python/test_open_local.py

The owner asked for this on 2026-11-09: Naota builds teaching decks under ~/Documents and names
them in chat, but chat links only worked for brain files, so the file name was dead text. POST
/files/open-local now asks the operating system to open the file.

The guard rails pinned here: nothing through a tunnel or a proxy, nothing outside the home
folder, only document types are opened, programs and scripts are merely revealed. No network is
used and nothing is actually launched.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-openlocal-')

import main  # noqa: E402
import local_open  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

problems = []


def check(label, passed, detail=''):
    tail = '' if passed or not detail else '  ' + str(detail)
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        problems.append(label)


def scratch_dir(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix)).resolve()


# A fake home folder with a deck, a script and an app bundle, plus a file elsewhere on disk that a
# symlink inside home points at.
home = scratch_dir('naota-home-')
elsewhere = scratch_dir('naota-outside-')
documents = home / 'Documents'
documents.mkdir()
deck = documents / '06 Vocab.html'
deck.write_text('<h1>x</h1>')
script = documents / 'run.command'
script.write_text('echo hi')
app_bundle = home / 'Applications' / 'Thing.app'
app_bundle.mkdir(parents=True)
foreign_file = elsewhere / 'a.html'
foreign_file.write_text('x')
escape_link = home / 'link-out.html'
escape_link.symlink_to(foreign_file)

# resolve_target and plan on their own.
check('absolute file in home resolves', local_open.resolve_target(str(deck), [home]) == deck)
file_uri = 'file://' + str(deck).replace(' ', '%20')
check('file:// URI with %20 resolves', local_open.resolve_target(file_uri, [home]) == deck)


def refusal_code(target):
    try:
        local_open.resolve_target(target, [home])
    except local_open.LocalOpenError as error:
        return error.code
    return 'none'


refused_targets = (
    ('Documents/06 Vocab.html', 'not_absolute'),
    (str(foreign_file), 'outside'),
    (str(escape_link), 'outside'),
    (str(home / 'nope.html'), 'missing'),
    (str(documents / '..' / '..' / foreign_file.name), 'outside'),
)
for target, expected in refused_targets:
    code = refusal_code(target)
    check(f'refuses {target!r} as {expected}', code == expected, code)
check('html opens', local_open.plan(deck) == 'open')
check('.command is only revealed', local_open.plan(script) == 'reveal')
check('.app bundle is only revealed', local_open.plan(app_bundle) == 'reveal')
check('plain folder opens', local_open.plan(documents) == 'open')

# The endpoint. Launching is replaced by a recorder, and the login gates are switched off.
launched = []
local_open.launch = lambda action, target: launched.append((action, target))
main.Path.home = staticmethod(lambda: home)
main.cfgmod.gate_active = lambda: False
main.cfgmod.auth_enabled = lambda: False
main.cfgmod.require_login = lambda: False

BASE = 'http://127.0.0.1:7777'
this_machine = TestClient(main.app, base_url=BASE, client=('127.0.0.1', 50000))
other_machine = TestClient(main.app, base_url=BASE, client=('203.0.113.9', 50000))
TUNNEL = {'cf-connecting-ip': '198.51.100.7'}


def open_request(path, browser=this_machine, **options):
    return browser.post('/files/open-local', data={'path': str(path)}, **options)


response = open_request(deck)
check(
    'local click opens the deck',
    response.status_code == 200
    and response.json().get('action') == 'open'
    and launched[-1] == ('open', deck),
    (response.status_code, response.text),
)
response = open_request(script)
check(
    'local click on a script only reveals it',
    response.status_code == 200 and launched[-1] == ('reveal', script),
)
launches_so_far = len(launched)


def nothing_new_launched():
    return len(launched) == launches_so_far


response = open_request(deck, headers=TUNNEL)
check(
    'through a tunnel: 403',
    response.status_code == 403 and nothing_new_launched(),
    response.status_code,
)
response = open_request(deck, browser=other_machine)
check(
    'from another machine: 403',
    response.status_code == 403 and nothing_new_launched(),
    response.status_code,
)
response = open_request(foreign_file)
check(
    'outside home: 400, nothing launched',
    response.status_code == 400 and nothing_new_launched(),
    response.status_code,
)
response = open_request(home / 'gone.html')
check(
    'missing file: 404',
    response.status_code == 404 and response.json().get('code') == 'missing',
    response.status_code,
)
response = open_request(deck, headers={'origin': 'http://evil.example'})
check(
    'cross-origin POST is blocked',
    response.status_code == 403 and nothing_new_launched(),
    response.status_code,
)


# GET tells the dashboard whether drawing such a link makes sense for this browser.
def availability(browser=this_machine, **options):
    return browser.get('/files/open-local', **options).json()


local_open.can_launch = lambda: True
check('on this machine: available', availability() == {'available': True})
check('through a tunnel: not available', availability(headers=TUNNEL) == {'available': False})
check('from another machine: not available', availability(other_machine) == {'available': False})
local_open.can_launch = lambda: False
check(
    'a machine with nothing to open files with: not available',
    availability() == {'available': False},
)
real_exists = main.os.path.exists
main.os.path.exists = lambda path: True if str(path) == '/.dockerenv' else real_exists(path)
local_open.can_launch = lambda: True
try:
    check('inside Docker: not available', availability() == {'available': False})
    response = open_request(deck)
    check(
        'inside Docker: a click is refused too',
        response.status_code == 403 and nothing_new_launched(),
        response.status_code,
    )
finally:
    main.os.path.exists = real_exists
check('asking never launched anything', nothing_new_launched())

if problems:
    raise SystemExit(f'\nFAIL - test_open_local: {len(problems)} check(s) failed')
print('\nOK - test_open_local: all pass')
