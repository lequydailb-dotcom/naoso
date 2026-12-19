"""Creating or renaming a file must never wipe out another file. Run by hand or in CI:

    python tests/run.py files_create_no_overwrite

Offline. The dashboard's "New file" used to post an empty save to /files/write, so picking a name
already in use erased that file's content. /files/rename onto a used name destroyed the other
file too (on Linux and macOS Path.rename replaces without a word). Checked here: create=1 turns a
used name away with 409 and code "exists" while the old content survives; eight simultaneous
creates of one name yield exactly one winner; a plain editor save still overwrites; and a rename
onto another file is refused with both files left in place.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path, see tests/python/_paths.py)
import asyncio
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-createtest-'))

import main  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


SURVIVOR = 'old content that must survive'
brain_dir = Path(tempfile.mkdtemp(prefix='naota-createbrain-')).resolve()
(brain_dir / 'note.md').write_text(SURVIVOR, encoding='utf-8')
(brain_dir / 'other.md').write_text('the other file', encoding='utf-8')
(brain_dir / 'Projects').mkdir()

real_brain_root = main._brain_root
main._brain_root = lambda brain: str(brain_dir)
os.environ['NAOTA_FILES_ROOT'] = 'brain'  # every path below is relative to the brain


def answer(coroutine):
    """Await a route handler and return (status, body) for both dict and JSONResponse replies."""
    reply = asyncio.run(coroutine)
    if isinstance(reply, dict):
        return 200, reply
    return reply.status_code, json.loads(bytes(reply.body).decode('utf-8'))


def write(path, content, create):
    return answer(main.files_write(brain='brain', path=path, content=content, create=create))


def rename(path, new_name):
    return answer(main.files_rename(brain='brain', path=path, newname=new_name))


def read(name):
    return (brain_dir / name).read_text(encoding='utf-8')


RACERS = 8

try:
    # Part 1: create=1 makes a brand new file.
    status, body = write('new.md', '', '1')
    check(
        'create: an unused name is created',
        status == 200 and body.get('ok') is True and (brain_dir / 'new.md').is_file(),
    )
    status, body = write('Projects/plan.md', '# Plan', '1')
    check(
        'create: the supplied content is written',
        status == 200 and read('Projects/plan.md') == '# Plan',
    )

    # Part 2: create=1 on a used name is refused and the old content is untouched.
    status, body = write('note.md', '', '1')
    check('create: a used name gets 409', status == 409)
    check(
        "create: the reply has code 'exists' plus a message",
        body.get('code') == 'exists' and bool(body.get('error')),
    )
    check('CANARY: the existing file still has its content', read('note.md') == SURVIVOR)
    status, body = write('Projects', '', '1')
    check(
        "create: a folder with that name also counts as 'exists'",
        status == 409 and body.get('code') == 'exists' and (brain_dir / 'Projects').is_dir(),
    )

    # Part 3: several creates of one name at the very same moment, exactly one winner.
    outcomes = []
    start_line = threading.Barrier(RACERS)

    def racer(number):
        start_line.wait()
        outcomes.append((number, *write('race.md', f'writer {number}', '1')))

    workers = [threading.Thread(target=racer, args=(n,)) for n in range(RACERS)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    winners = [outcome for outcome in outcomes if outcome[1] == 200]
    check('race: exactly one of eight creates wins', len(winners) == 1)
    check(
        'race: every other caller hears the name is taken',
        sorted(outcome[1] for outcome in outcomes) == [200] + [409] * 7,
    )
    check(
        "race: the file holds the winner's content",
        winners and read('race.md') == f'writer {winners[0][0]}',
    )

    # Part 4: a plain editor save still overwrites, as before. Called directly, FastAPI does not
    # fill in a missing form field, so the editor's "no create" arrives as create="".
    status, body = write('new.md', 'saved by the editor', '')
    check(
        'save without create still overwrites the open file',
        status == 200 and read('new.md') == 'saved by the editor',
    )
    status, body = write('new.md', 'again', '0')
    check(
        'save with create=0 behaves like a plain save', status == 200 and read('new.md') == 'again'
    )

    # Part 5: renaming onto another file is refused and both files remain.
    status, body = rename('note.md', 'other.md')
    check(
        "rename: a name held by another file gets 409 with code 'exists'",
        status == 409 and body.get('code') == 'exists',
    )
    check(
        'CANARY: the rename destroyed neither file',
        read('note.md') == SURVIVOR and read('other.md') == 'the other file',
    )
    status, body = rename('note.md', 'Projects')
    check(
        'rename: a folder with that name is refused as well',
        status == 409 and (brain_dir / 'note.md').is_file(),
    )
    status, body = rename('note.md', 'renamed.md')
    check(
        'rename: an unused name still works',
        status == 200 and read('renamed.md') == SURVIVOR and not (brain_dir / 'note.md').exists(),
    )
    status, body = rename('renamed.md', 'Renamed.md')
    check(
        'rename: the same file with different letter case is allowed',
        status == 200 and read('Renamed.md') == SURVIVOR,
    )
    status, body = rename('missing.md', 'x.md')
    check('rename: a file that does not exist is still 404', status == 404)
finally:
    main._brain_root = real_brain_root
    os.environ.pop('NAOTA_FILES_ROOT', None)

if failed_checks:
    print(f'\n{len(failed_checks)} FAILED: ' + '; '.join(failed_checks))
    sys.exit(1)
print('\nall ok')
