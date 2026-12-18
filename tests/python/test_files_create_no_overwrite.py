"""Creating or renaming a file never replaces a different file. Run by hand or in CI:

    python tests/run.py files_create_no_overwrite

No network. The dashboard's "New file" used to send an empty save to /files/write, so picking a
name already in use wiped that file's content, and /files/rename onto a used name destroyed the
other file (Path.rename replaces without a word on Linux and macOS). Covered: create=1 refuses a
used name with 409 and code "exists" and the old content survives; two simultaneous creates have
exactly one winner; a plain save from the editor still replaces; a rename onto another file is
refused and both files survive.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (tests/python/_paths.py)
import asyncio
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-createtest-'))

import main  # noqa: E402

_failures = []


def expect(name, cond):
    print(('ok  ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


OLD_CONTENT = 'old content that must survive'
BRAIN = Path(tempfile.mkdtemp(prefix='naota-createbrain-')).resolve()
(BRAIN / 'note.md').write_text(OLD_CONTENT, encoding='utf-8')
(BRAIN / 'other.md').write_text('the other file', encoding='utf-8')
(BRAIN / 'Projects').mkdir()

real_brain_root = main._brain_root
main._brain_root = lambda brain: str(BRAIN)
os.environ['NAOTA_FILES_ROOT'] = 'brain'  # every path below is relative to the brain


def call(coro):
    """Run a route coroutine and return (status, body), whether it gave a dict or a JSONResponse."""
    answer = asyncio.run(coro)
    if isinstance(answer, dict):
        return 200, answer
    return answer.status_code, json.loads(bytes(answer.body).decode('utf-8'))


def write(path, content='', create='1'):
    return call(main.files_write(brain='brain', path=path, content=content, create=create))


def rename(path, newname):
    return call(main.files_rename(brain='brain', path=path, newname=newname))


def text(name):
    return (BRAIN / name).read_text(encoding='utf-8')


try:
    # 1. create=1 makes a new file.
    status, body = write('new.md')
    expect(
        'create: a free name is created',
        status == 200 and body.get('ok') is True and (BRAIN / 'new.md').is_file(),
    )
    status, _ = write('Projects/plan.md', '# Plan')
    expect(
        'create: the content given is written',
        status == 200 and text('Projects/plan.md') == '# Plan',
    )

    # 2. create=1 on a used name is refused and the old content stays.
    status, body = write('note.md')
    expect('create: a taken name answers 409', status == 409)
    expect(
        "create: the answer carries code 'exists' and a sentence",
        body.get('code') == 'exists' and bool(body.get('error')),
    )
    expect('CANARY: the existing file keeps its content', text('note.md') == OLD_CONTENT)
    status, body = write('Projects')
    expect(
        "create: a folder of that name is also 'exists'",
        status == 409 and body.get('code') == 'exists' and (BRAIN / 'Projects').is_dir(),
    )

    # 3. Eight creates of one name released at the same moment: exactly one wins.
    RACERS = 8
    outcomes = []
    start_line = threading.Barrier(RACERS)

    def racer(index):
        start_line.wait()
        outcomes.append((index, *write('race.md', f'writer {index}')))

    threads = [threading.Thread(target=racer, args=(index,)) for index in range(RACERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [outcome for outcome in outcomes if outcome[1] == 200]
    expect('race: exactly one of eight creates wins', len(winners) == 1)
    expect(
        'race: the others are told the name is taken',
        sorted(outcome[1] for outcome in outcomes) == [200] + [409] * (RACERS - 1),
    )
    expect(
        "race: the file holds the winner's content",
        winners and text('race.md') == f'writer {winners[0][0]}',
    )

    # 4. A plain save from the editor still replaces, as before. Called directly, FastAPI does
    # not fill in a missing form field, so the editor's "no create" arrives as create="".
    status, _ = write('new.md', 'saved by the editor', create='')
    expect(
        'save without create: still writes over the open file',
        status == 200 and text('new.md') == 'saved by the editor',
    )
    status, _ = write('new.md', 'again', create='0')
    expect('save with create=0: same as a plain save', status == 200 and text('new.md') == 'again')

    # 5. A rename onto another file is refused and both files stay.
    status, body = rename('note.md', 'other.md')
    expect(
        "rename: a name owned by another file answers 409 with code 'exists'",
        status == 409 and body.get('code') == 'exists',
    )
    expect(
        'CANARY: rename destroyed neither file',
        text('note.md') == OLD_CONTENT and text('other.md') == 'the other file',
    )
    status, _ = rename('note.md', 'Projects')
    expect(
        'rename: a folder of that name is refused too',
        status == 409 and (BRAIN / 'note.md').is_file(),
    )
    status, _ = rename('note.md', 'renamed.md')
    expect(
        'rename: a free name still works',
        status == 200 and text('renamed.md') == OLD_CONTENT and not (BRAIN / 'note.md').exists(),
    )
    status, _ = rename('renamed.md', 'Renamed.md')
    expect(
        'rename: the same file under another letter case is allowed',
        status == 200 and text('Renamed.md') == OLD_CONTENT,
    )
    status, _ = rename('missing.md', 'x.md')
    expect('rename: a missing file is still 404', status == 404)
finally:
    main._brain_root = real_brain_root
    os.environ.pop('NAOTA_FILES_ROOT', None)

if _failures:
    print(f'\n{len(_failures)} FAILED: ' + '; '.join(_failures))
    sys.exit(1)
print('\nall ok')
