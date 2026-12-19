"""Mascot menu editing: the owner adds features and changes their order (Settings > Mascot).

    python tests/run.py pet_menu -v

The owner's words: "Chỉ cần thêm và sắp xếp vị trí thôi là ok rồi." A save may add or move
items; saving from a stale revision is a conflict; a corrupted stored value is never
overwritten. The real host runs against a temporary state folder and no model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import re
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-petmenu-')

import main  # noqa: E402
import pet_menu  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:300] + ']'
    print(line)
    if not passed:
        failures.append(label)


main.cfgmod.gate_active = lambda: False
client = TestClient(main.app, base_url='http://127.0.0.1')
DEFAULTS = list(pet_menu.DEFAULT_ITEMS)
KEY = pet_menu.SETTINGS_KEY
settings = main.cfgmod


def menu():
    return client.get('/pet/menu').json()['menu']


def save(items, revision, **extra_fields):
    form = {'items': json.dumps(items), 'base_rev': str(revision)}
    form.update(extra_fields)
    return client.post('/pet/menu', data=form)


def refused_as(response, status, code):
    return response.status_code == status and response.json()['code'] == code


def stored_items():
    return settings.read_settings()[KEY]['items']


def edit_stored(change):
    """Load the settings, let `change` mutate them in place, and write them back."""
    current = settings.read_settings()
    change(current)
    settings.write_settings(current)
    return current


# ---- a Naota that never saved a menu ------------------------------------------------------
fresh = menu()
check(
    'with nothing saved the six default items are shown',
    fresh['state'] == 'default' and fresh['items'] == DEFAULTS and fresh['rev'] == 0,
    fresh,
)
check(
    'those defaults are the classic pet menu, same order',
    DEFAULTS == ['chat', 'agent', 'workflow', 'mic', 'pet', 'teams'],
)

# ---- adding and reordering ---------------------------------------------------------------
layout = ['teams', 'chat', 'agent', 'workflow', 'mic', 'pet', 'tasks']
response = save(layout, 0)
check(
    'a save that adds a feature and reorders succeeds',
    response.status_code == 200 and response.json()['ok'],
    response.text,
)
current = menu()
check(
    'reading back gives the same order',
    current['state'] == 'custom' and current['items'] == layout,
    current,
)
check('the revision goes up with every save', current['rev'] == 1, current)
stored = settings.read_settings()[KEY]
check(
    'the stored shape is {schemaVersion, rev, items:[{actionId}]}',
    stored.get('schemaVersion') == 1 and stored['items'][0] == {'actionId': 'teams'},
    stored,
)
pet_look = (settings.read_settings().get('dashboard') or {}).get('pet') or {}
check("the menu is kept apart from dashboard.pet (the pet's appearance)", 'menu' not in pet_look)

# ---- saves that must be refused ------------------------------------------------------------
response = save(layout + ['tasks'], 1)
check('a feature cannot appear twice', refused_as(response, 400, 'bad'), response.text)
response = save(layout + ['javascript:alert(1)'], 1)
check('an unknown id cannot be added', refused_as(response, 400, 'bad'), response.text)
response = save(layout + ['made-up'], 1)
check('nor one that merely looks like a real id', response.status_code == 400, response.text)
response = client.post('/pet/menu', data={'items': '{nope', 'base_rev': '1'})
check(
    'a body that is not a JSON list is rejected',
    response.status_code == 400 and not response.json()['ok'],
    response.text,
)
check(
    'none of the rejected saves changed the stored menu',
    menu()['items'] == layout and menu()['rev'] == 1,
)

# ---- two windows editing at once -----------------------------------------------------------
response = save(layout + ['files'], 0)
check(
    'saving from an outdated revision returns 409 conflict',
    refused_as(response, 409, 'conflict'),
    response.text,
)
check(
    'the conflict reply includes the current menu to reload',
    response.json()['menu']['items'] == layout,
    response.text,
)
check('nothing was overwritten by the conflicting save', menu()['items'] == layout)

# ---- removing items, all the way to an empty menu ------------------------------------------
# Owner: "tắt luôn cả các chức năng mặc định ... tất cả đều là nút X, có thể tắt hết sạch được luôn".
response = save([item for item in layout if item != 'mic'], 1)
check(
    'a default item can be taken out',
    response.status_code == 200 and 'mic' not in menu()['items'],
    response.text,
)
response = save(['tasks', 'chat'], 2)
check(
    'added items can go too, several in one save',
    response.status_code == 200 and menu()['items'] == ['tasks', 'chat'],
    response.text,
)
response = save([], 3)
check(
    'the menu can be left completely empty',
    response.status_code == 200 and menu()['items'] == [] and menu()['state'] == 'custom',
    response.text,
)
check('an empty menu does not snap back to the six defaults', menu()['items'] == [])
response = save(['mic', 'chat'], 4)
check(
    'a removed default can be added back like any feature',
    response.status_code == 200 and menu()['items'] == ['mic', 'chat'],
    response.text,
)


# ---- menus written by older builds with "hidden" flags -------------------------------------
def with_hidden_mic(config):
    config[KEY]['items'] = [
        {'actionId': 'chat'},
        {'actionId': 'mic', 'hidden': True},
        {'actionId': 'pet'},
    ]


edit_stored(with_hidden_mic)
current = menu()
check(
    'an item hidden by an older save now counts as removed (the pet never showed it)',
    current['items'] == ['chat', 'pet'] and current['hidden'] == [],
    current,
)
response = save(['chat', 'pet', 'files'], current['rev'], hidden=json.dumps(['files']))
check(
    'an older dashboard that still sends `hidden` has those items dropped',
    response.status_code == 200 and menu()['items'] == ['chat', 'pet'],
    response.text,
)
config = settings.read_settings()
config[KEY]['items'][0]['hidden'] = 'yes'
settings.write_settings(config)
check(
    'a hidden flag that is not a boolean marks the stored menu damaged',
    menu()['state'] == 'invalid',
)
config[KEY]['items'][0].pop('hidden')
settings.write_settings(config)
check('removing the bad flag makes the menu valid again', menu()['state'] == 'custom')

# ---- an id that a newer Naota dropped ------------------------------------------------------
edit_stored(lambda config: config[KEY]['items'].insert(1, {'actionId': 'old-feature'}))
current = menu()
check(
    'an id this build does not know is kept rather than lost',
    'old-feature' in current['items'] and current['state'] == 'custom',
    current,
)
response = save(current['items'] + ['models'], current['rev'])
check(
    'a later save can leave it where it is',
    response.status_code == 200 and menu()['items'][1] == 'old-feature',
    response.text,
)
response = save([item for item in menu()['items'] if item != 'old-feature'], menu()['rev'])
check(
    'or take it out',
    response.status_code == 200 and 'old-feature' not in menu()['items'],
    response.text,
)

# ---- damaged stored values -----------------------------------------------------------------
DAMAGED = (
    ('newer schema', {'schemaVersion': 99, 'rev': 4, 'items': []}),
    ('items not a list', {'schemaVersion': 1, 'rev': 4, 'items': 'chat'}),
    (
        'duplicate',
        {'schemaVersion': 1, 'rev': 4, 'items': [{'actionId': 'chat'}, {'actionId': 'chat'}]},
    ),
    ('not an object', 'garbage'),
)


def store_raw(value):
    config = settings.read_settings()
    config[KEY] = value
    settings.write_settings(config)


for reason, broken in DAMAGED:
    store_raw(broken)
    current = menu()
    check(
        f'damaged ({reason}): the defaults are shown in the meantime',
        current['state'] == 'invalid' and current['items'] == DEFAULTS,
        current,
    )
    response = save(DEFAULTS + ['files'], current['rev'])
    check(
        f'damaged ({reason}): saving over it is refused',
        refused_as(response, 409, 'invalid_saved'),
        response.text,
    )
    check(
        f'damaged ({reason}): the stored value is untouched',
        settings.read_settings()[KEY] == broken,
    )

# ---- the very first save over the defaults ---------------------------------------------------
edit_stored(lambda config: config.pop(KEY, None))
response = save(['chat', 'agent', 'workflow', 'mic', 'pet'], 0)
check(
    'the first save can already drop a default item',
    response.status_code == 200 and 'teams' not in menu()['items'],
    response.text,
)

# ---- the dashboard catalog matches the server list --------------------------------------------
menu_js = (ROOT / 'dashboard' / 'pet-menu.js').read_text(encoding='utf-8')
catalog_start = menu_js.index('var CATALOG = [')
catalog_block = menu_js[catalog_start : menu_js.index('];', catalog_start)]
catalog_ids = re.findall(r"(?:action|page)\('([a-z]+)', '", catalog_block)
check(
    'CATALOG in pet-menu.js equals pet_menu.KNOWN_ACTIONS',
    catalog_ids == list(pet_menu.KNOWN_ACTIONS),
    (catalog_ids, pet_menu.KNOWN_ACTIONS),
)
DEFAULTS_LINE = r"var DEFAULT_ITEMS = \['chat', 'agent', 'workflow', 'mic', 'pet', 'teams'\];"
check('and it has the same six defaults', re.search(DEFAULTS_LINE, menu_js) is not None)
NOT_PAGES = ('agent', 'workflow', 'mic', 'pet', 'chat', 'teams')
ui_targets = (ROOT / 'server' / 'ui_targets.py').read_text(encoding='utf-8')
for action in pet_menu.KNOWN_ACTIONS:
    if action in NOT_PAGES:
        continue
    check(f'page {action} is a page id the app really has', f'"{action}"' in ui_targets)

print('\nĐỎ: %d' % len(failures) if failures else '\nXANH')
raise SystemExit(1 if failures else 0)
