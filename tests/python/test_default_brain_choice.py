"""Which brain is the default is the owner's choice, so the original default can be deleted.

Pick another brain as the default and the old one becomes an ordinary, deletable brain. Exercises
server/default_brain.py, POST /brains/default, GET /brains/ties and everything that follows the
default around.

    python tests/run.py default_brain_choice
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (tests/python/_paths.py)
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='nt-defbrain-state-'))
BRAINS = Path(tempfile.mkdtemp(prefix='nt-defbrain-brains-')).resolve()
os.environ['BRAINS_DIR'] = str(BRAINS)

import main  # noqa: E402
import brain_ident  # noqa: E402
import default_brain  # noqa: E402
import git_brain as gb  # noqa: E402
import mcp_hub  # noqa: E402
import image_gen  # noqa: E402

FALLBACK = 'Brain Default'
failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def payload(response):
    """Route handlers hand back either a JSONResponse or a plain dict."""
    return json.loads(response.body) if hasattr(response, 'body') else response


def status(response):
    return getattr(response, 'status_code', 0)


def run(coroutine):
    return asyncio.run(coroutine)


def brain_with_note(name, text, **mkdir_options):
    folder = BRAINS / name
    folder.mkdir(parents=True, **mkdir_options)
    (folder / 'n.md').write_text(text, encoding='utf-8')
    return folder


def pointer_file():
    return BRAINS / default_brain.POINTER_FILE


main.BRAINS_DIR = str(BRAINS)
old = brain_with_note(FALLBACK, 'old', exist_ok=True)
shop = brain_with_note('Shop', 'shop')

# The module by itself
check('with no choice made the default is Brain Default', default_brain.folder(BRAINS) == FALLBACK)
tricky_names = ('', '.', '..', '../x', 'a/b', '.hidden', ' pad', 'a\\b')
check(
    'valid_folder rejects path tricks and hidden names',
    not any(default_brain.valid_folder(name) for name in tricky_names),
)
check(
    'valid_folder accepts a plain name with spaces and accents',
    default_brain.valid_folder('Ngọc Thu Phạm'),
)
check(
    'set_folder rejects a folder that does not exist',
    default_brain.set_folder(BRAINS, 'Nope') == (False, 'missing'),
)
check(
    'set_folder rejects a bad name',
    default_brain.set_folder(BRAINS, '../Shop') == (False, 'invalid'),
)
check('a rejected choice writes no file', not default_brain.pointer_path(BRAINS).exists())
pointer_file().write_text('{not json', encoding='utf-8')
check('an unreadable pointer means Brain Default', default_brain.folder(BRAINS) == FALLBACK)
pointer_file().write_text(json.dumps({'folder': '../etc'}), encoding='utf-8')
check('a pointer holding a bad name means Brain Default', default_brain.folder(BRAINS) == FALLBACK)
pointer_file().unlink()

# While it is still the default, the old default cannot be deleted
refused = run(main.delete_brain(name=FALLBACK, confirm=FALLBACK))
check('deleting the current default is refused', status(refused) == 400)
refusal = payload(refused).get('error', '')
check(
    'the refusal explains the way forward',
    'mặc định trước' in refusal or 'default first' in refusal,
)

# Shop becomes the default
chosen = payload(run(main.brain_set_default(brain='path:' + str(shop))))
check('POST /brains/default answers ok', chosen.get('ok') is True and chosen.get('name') == 'Shop')
check('and reports the previous default', chosen.get('previous') == FALLBACK)
stored = json.loads(pointer_file().read_text(encoding='utf-8'))
check('the choice is a file at the top of BRAINS_DIR', stored.get('folder') == 'Shop')
check(
    'the pointer is a text file the GitHub backup carries',
    gb.la_file_chu(default_brain.POINTER_FILE) and not gb._backup_skip(default_brain.POINTER_FILE),
)
check('_default_brain_dir follows the choice', main._default_brain_dir().resolve() == shop)
check("the short name 'brain' now means Shop", Path(main._brain_root('brain')).resolve() == shop)
check(
    'brain_ident agrees',
    brain_ident.same_brain('brain', str(shop)) and not brain_ident.same_brain('brain', str(old)),
)
check("the MCP hub's 'brain' is Shop", mcp_hub._brain_tu_phien('brain') == str(shop))
check(
    'image generation falls back to Shop as its vault',
    Path(image_gen._default_vault()).resolve() == shop,
)

listed = main._list_brains_sync()['brains']
default_flags = {entry['name']: entry['is_default'] for entry in listed}
check(
    'the brain list flags Shop, and only Shop, as the default',
    default_flags == {FALLBACK: False, 'Shop': True},
)
check(
    'the pointer file does not show up as a brain',
    all(not entry['name'].startswith('.') for entry in listed),
)

again = run(main.brain_set_default(brain='Shop'))
check('choosing the current default again changes nothing', payload(again).get('unchanged') is True)
outside = run(main.brain_set_default(brain='path:/etc'))
check('a folder outside BRAINS_DIR cannot become the default', status(outside) == 404)
(shop / 'sub').mkdir()
nested = run(main.brain_set_default(brain='path:' + str(shop / 'sub')))
check('a folder inside a brain cannot become the default', status(nested) == 404)

# The old default keeps its loops: the scheduler now needs it on its list
scheduled = {
    str(Path(main._brain_root(brain)).resolve()) for brain in main.loop_feature.scheduler_brains()
}
check("the old default stays on the loop scheduler's list", str(old) in scheduled)

# Now the old default is deleted like any other brain
ties = payload(run(main.brain_ties(brain='path:' + str(old))))
check(
    'GET /brains/ties answers for the old default',
    ties.get('ok') is True and 'bots' in ties and 'loops' in ties,
)
deleted = run(main.delete_brain(name=FALLBACK, confirm=FALLBACK))
check('the old default can be deleted now', payload(deleted).get('ok') is True)
check('it is gone from BRAINS_DIR', not old.exists())
check('a tombstone carries the delete', (BRAINS / gb.TOMBSTONE_DIR / 'Brain Default.json').exists())
main._default_brain_dir()
main._ensure_default_brain()
check('neither the next call nor startup brings Brain Default back', not old.exists())
check('the backup no longer shields it', main._default_brain_dir().name == 'Shop')

kept = run(main.delete_brain(name='Shop', confirm='Shop'))
check('the new default cannot be deleted', status(kept) == 400 and shop.is_dir())

# A sync restores the CHOSEN default, never the old one
mirror = Path(tempfile.mkdtemp(prefix='nt-defbrain-mirror-'))
gb._git(str(mirror), 'init')
(mirror / FALLBACK).mkdir()
(mirror / FALLBACK / 'n.md').write_text('old', encoding='utf-8')
gb._restore_missing_brains(str(BRAINS), str(mirror), {main._default_brain_dir().name})
check('a tombstoned old default is not restored from the backup', not old.exists())

# Ties: before a delete, the bots answering from the brain are named
team = BRAINS / 'Team'
team.mkdir()
fake_bots = [
    {'id': 'b1', 'name': 'Zalo Shop', 'brain': str(team)},
    {
        'id': 'b2',
        'name': 'Uses an agent',
        'brain': 'brain',
        'agent': {'brain': str(team), 'slug': 'x'},
    },
    {'id': 'b3', 'name': 'Elsewhere', 'brain': 'brain'},
]
real_list_bots = main.chatbot_store.list_bots
main.chatbot_store.list_bots = lambda: fake_bots
try:
    team_ties = payload(run(main.brain_ties(brain='Team')))
finally:
    main.chatbot_store.list_bots = real_list_bots
check(
    'ties name the bots that answer from the brain or use its agent',
    sorted(bot['name'] for bot in team_ties.get('bots', [])) == ['Uses an agent', 'Zalo Shop'],
)
outside_ties = run(main.brain_ties(brain='path:/etc'))
check('ties refuse a folder outside BRAINS_DIR', status(outside_ties) == 404)

print()
print(f'{len(failures)} FAIL: {failures}' if failures else 'ALL PASS')
sys.exit(1 if failures else 0)
