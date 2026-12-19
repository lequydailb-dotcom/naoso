"""Reinstalling a Store pack hands its assistants back to Auto with no prompt (owner, 2026-11-11).

    python tests/run.py pack_reinstall_auto

Offline: no model and no real brain, but the real routes, installer and registry.

What the owner hit: in the "PSC Advisor" brain the pack "ECC: Engineering team" brings 17
assistants. After uninstall plus install, every one of the 17 cards read "Auto: needs
confirmation" and had to be opened and answered one at a time, and the next reinstall asked
all over again. Three requests came out of it, and this file holds all three:

1. When a pack puts its own assistant back under the same name, that is the same assistant and
   nobody is asked. A file the OWNER wrote under an old name still triggers the question.
2. Where a question is unavoidable, a single button answers it for the entire pack.
3. An assistant with Auto off and no open goal never needs a question, since neither answer
   would start anything.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import io
import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-pack-auto-')
os.environ['NAOTA_STATE_DIR'] = STATE
BRAIN = Path(tempfile.mkdtemp(prefix='naota-pack-auto-brain-')).resolve()
AGENTS = BRAIN / 'agents'
AGENTS.mkdir()

import main  # noqa: E402
import agent_presence  # noqa: E402
import pack_install  # noqa: E402
import pack_vault  # noqa: E402
import resonance_store as RS  # noqa: E402
from routes import packs as packs_route  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:400] + ']'
    print(line)
    if not passed:
        failures.append(label)


published = []


async def record_publish(event):
    published.append(event)


AGENTS_CHANGED = {'type': 'resonance_agents'}

main._CHAT_RUNTIME.publish = record_publish
# The pack routes only answer a signed-in session.
packs_route._DEPS.co_phien = lambda request: True
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
store = main._resonance_store()
OWNER = RS.Principal('owner', 'owner', str(BRAIN))
BRAIN_ARG = f'?brain={BRAIN}'


def build_pack_zip(pack_id: str, title: str, agents: dict) -> bytes:
    listed = ', '.join(agents)
    manifest = '\n'.join(
        [
            'format: naota-pack',
            'spec: 1',
            f'id: {pack_id}',
            'version: 1.0.0',
            f'name: {{vi: "{title}", en: "{title} EN"}}',
            'description: {vi: "Thử"}',
            'compat: {app: ">=0.1.0"}',
            'provides:',
            f'  agents: [{listed}]',
            '',
        ]
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(f'{pack_id}/naota-pack.yaml', manifest)
        for slug, prompt in agents.items():
            front = f'---\ntype: agent\nname: {slug}\nslug: {slug}\n---\n'
            archive.writestr(f'{pack_id}/agents/{slug}.md', front + prompt + '\n')
    return buffer.getvalue()


TEAM = 'acme.team'
TEAM_SLUGS = ('plan', 'review', 'clean')
TEAM_ZIP = build_pack_zip(
    TEAM, 'Đội thử', {'plan': 'You plan.', 'review': 'You review.', 'clean': 'You clean.'}
)
TEAM_TITLES = ('Đội thử', 'Đội thử EN')


def ok_json(response):
    assert response.status_code == 200, response.text
    return response.json()


def install(archive: bytes) -> dict:
    staged = pack_install.soi(archive, 'pack.zip')
    assert staged.get('ok'), staged
    body = {
        'staging_id': staged['staging_id'],
        'consent_sha256': staged['sha256'],
        'brain': str(BRAIN),
    }
    return ok_json(client.post('/packs/install', json=body))


def uninstall(pack_id: str) -> dict:
    return ok_json(client.post('/packs/uninstall', json={'id': pack_id}))


def partners() -> dict:
    """The Auto list as the Partners page reads it, keyed by slug (this also runs the sync)."""
    agents = client.get('/resonance/agents' + BRAIN_ARG).json()['agents']
    return {agent['slug']: agent for agent in agents}


def set_auto(slug: str, enabled: bool) -> dict:
    response = client.post(
        '/resonance/agents/toggle' + BRAIN_ARG, json={'slug': slug, 'enabled': enabled}
    )
    return ok_json(response)['agent']


def confirm(**body):
    return client.post('/resonance/agents/confirm' + BRAIN_ARG, json=body)


def agent(slug):
    return store.agent(str(BRAIN), slug)


def audit_trail(agent_key: str) -> list:
    trail = []
    for event in store.agent_events(str(BRAIN), agent_key):
        payload = event['payload']
        trail.append((event['kind'], payload.get('reason') or payload.get('origin') or ''))
    return trail


def write_agent(slug, name, prompt):
    path = AGENTS / f'{slug}.md'
    path.write_text(f'---\nname: {name}\n---\n{prompt}\n', encoding='utf-8')
    return path


def open_goal(owner_agent: dict, tag: str) -> str:
    """Create an open goal for `owner_agent` the way the host would, without a model."""
    session = f's-{tag}'
    intent = store.add_intent(OWNER, session, 1, 'Lo giúp bản hướng dẫn')
    intent_id = intent['id'] if isinstance(intent, dict) else intent
    goal, _created = store.create(
        OWNER,
        intent_id,
        {'understanding': 'Bản hướng dẫn', 'constraints': [], 'criteria': []},
        f'key-{tag}',
        session_id=session,
        agent_key=owner_agent['agent_key'],
        agent_version=owner_agent['config_version'],
    )
    return goal.id


# ---- 1. the reported case: uninstall then install, and no one is asked ---------------------
install(TEAM_ZIP)
plan = set_auto('plan', True)
review = set_auto('review', True)
# The host knows "clean" (it chatted once) but its Auto switch was never turned on.
clean = store.agent_register(OWNER, 'clean')
plan_goal = open_goal(agent('plan'), 'plan')
rows = partners()
check(
    'the list names the Store pack behind an assistant file, by id and by title',
    rows['plan']['pack'] == TEAM
    and rows['plan']['pack_name'] in TEAM_TITLES
    and rows['clean']['pack'] == TEAM,
    rows['plan'],
)
check(
    'a disabled pack keeps its title (its assistants are still in the brain)',
    pack_install.doc_so()[TEAM].get('enabled') is False
    and agent_presence.pack_name(TEAM) in TEAM_TITLES,
)
check(
    'an unknown or path-like pack id is shown as the id itself',
    agent_presence.pack_name('acme.nothing') == 'acme.nothing'
    and agent_presence.pack_name('../x') == '../x',
)
check(
    'while the assistant is active its origin is on record',
    store.agent_origins(str(BRAIN)).get(plan['agent_key']) == 'pack:' + TEAM,
)

for attempt in (1, 2):
    published.clear()
    uninstall(TEAM)
    statuses = {slug: agent(slug)['status'] for slug in TEAM_SLUGS}
    check(
        f'pass {attempt}: right after uninstall all three keys are missing',
        set(statuses.values()) == {'missing'} and not (AGENTS / 'plan.md').exists(),
        statuses,
    )
    check(f'pass {attempt}: open tabs hear about it', AGENTS_CHANGED in published, published)
    published.clear()
    install(TEAM_ZIP)
    restored = {slug: agent(slug) for slug in TEAM_SLUGS}
    check(
        f'pass {attempt}: reinstall brings all three back with no click',
        all(entry['status'] == 'active' for entry in restored.values()),
        restored,
    )
    check(
        f'pass {attempt}: the keys are unchanged, so goals and chats follow them',
        restored['plan']['agent_key'] == plan['agent_key']
        and restored['review']['agent_key'] == review['agent_key']
        and restored['clean']['agent_key'] == clean['agent_key'],
    )
    check(
        f'pass {attempt}: each Auto switch is where it was',
        restored['plan']['enabled']
        and restored['review']['enabled']
        and not restored['clean']['enabled'],
    )
    check(f'pass {attempt}: open tabs hear about it again', AGENTS_CHANGED in published, published)
    rows = partners()
    waiting = [slug for slug, entry in rows.items() if entry['status'] == 'missing']
    check(
        f'pass {attempt}: no card is left waiting on the Partners page',
        not waiting,
        {slug: entry['status'] for slug, entry in rows.items()},
    )

check(
    'the audit trail shows the restore and why',
    ('restored', 'same_origin') in audit_trail(plan['agent_key']),
    audit_trail(plan['agent_key']),
)
check(
    'the open goal still belongs to the assistant',
    [goal.id for goal in store.list_open(OWNER, agent_key=plan['agent_key'])] == [plan_goal],
)
check(
    'config_version still moves on every state change (gates rely on it)',
    agent('plan')['config_version'] > plan['config_version'],
)

# ---- 2. an owner-written file under an old name still asks ---------------------------------
own_file = write_agent('own', 'Own', 'My first assistant.')
own = set_auto('own', True)
own_file.unlink()
check(
    'own assistant whose file was deleted by hand: missing',
    partners().get('own') is None and agent('own')['status'] == 'missing',
)
write_agent('own', 'Own', 'A different assistant under the old name.')
row = partners()['own']
check(
    'own assistant with Auto on and a file back: the owner is still asked',
    row['status'] == 'missing' and row['pack'] == '',
    row,
)

# A pack file that happens to use the name of the owner's lost assistant is not the pack's own.
own_file.unlink()
partners()
OTHER = 'acme.other'
install(build_pack_zip(OTHER, 'Gói khác', {'own': "The pack's assistant called own."}))
row = partners()['own']
check(
    "a pack file on the name of the owner's lost assistant still asks",
    row['status'] == 'missing'
    and row['pack'] == OTHER
    and agent('own')['agent_key'] == own['agent_key'],
    row,
)
response = confirm(agent_key=own['agent_key'], same=False)
check(
    'the owner can still answer that it is a new assistant',
    response.status_code == 200
    and response.json()['agent']['agent_key'] != own['agent_key']
    and not response.json()['agent']['enabled'],
    response.text,
)

# ---- 3. Auto off with nothing open: no question ever -----------------------------------------
note_file = write_agent('note', 'Note', 'Takes notes.')
note = store.agent_register(OWNER, 'note')
note_file.unlink()
partners()
check(
    'Auto off: the key still turns missing along with its file',
    agent('note')['status'] == 'missing',
)
write_agent('note', 'Note', 'Takes notes, rewritten.')
row = partners()['note']
check(
    'Auto off, no open goal, file back: restored silently with the switch still off',
    row['status'] == 'active' and not row['enabled'] and row['agent_key'] == note['agent_key'],
    row,
)
check(
    'the audit trail gives its own reason',
    ('restored', 'nothing_open') in audit_trail(note['agent_key']),
    audit_trail(note['agent_key']),
)

busy_file = write_agent('busy', 'Busy', 'Has work.')
busy = set_auto('busy', True)
open_goal(agent('busy'), 'busy')
set_auto('busy', False)
busy_file.unlink()
partners()
write_agent('busy', 'Busy', 'Has work, rewritten.')
row = partners()['busy']
check(
    'Auto off but a goal still open: the owner is asked',
    row['status'] == 'missing' and row['goals_open'] == 1 and row['agent_key'] == busy['agent_key'],
    row,
)
check(
    'the store-level restore refuses it as well',
    store.agent_restore(str(BRAIN), busy['agent_key']) is None,
)
check(
    'and refuses a key that is not missing at all',
    store.agent_restore(str(BRAIN), note['agent_key']) is None,
)

# ---- 4. one button for every waiting card of a pack ----------------------------------------
# Recreate a machine upgraded from an older build: keys went missing before origins existed.
uninstall(TEAM)
database = sqlite3.connect(str(Path(STATE) / 'resonance.sqlite3'))
database.execute("DELETE FROM resonance_agent_events WHERE kind='origin'")
database.commit()
database.close()
install(TEAM_ZIP)
rows = partners()
check(
    'no recorded origin: Auto-on assistants wait, the Auto-off one with no goal does not',
    rows['plan']['status'] == 'missing'
    and rows['review']['status'] == 'missing'
    and rows['clean']['status'] == 'active',
    {slug: rows[slug]['status'] for slug in TEAM_SLUGS},
)
check(
    'waiting rows carry their pack so the page can group them',
    rows['plan']['pack'] == TEAM and rows['review']['pack'] == TEAM and rows['busy']['pack'] == '',
)
published.clear()
response = confirm(pack=TEAM, same=True)
check(
    'a single request confirms the entire pack',
    response.status_code == 200 and response.json().get('confirmed') == 2,
    response.text,
)
check('open tabs are told exactly once', published == [AGENTS_CHANGED], published)
rows = partners()
check(
    'both are the earlier assistants again, Auto on',
    all(rows[slug]['status'] == 'active' and rows[slug]['enabled'] for slug in ('plan', 'review'))
    and rows['plan']['agent_key'] == plan['agent_key'],
)
check('an assistant from outside the pack is left alone', rows['busy']['status'] == 'missing')
response = confirm(pack='acme.nothing', same=True)
check(
    'confirming an unknown pack changes nothing',
    response.status_code == 200 and response.json().get('confirmed') == 0,
    response.text,
)
check(
    'after the confirmation the origin is recorded, so a later reinstall asks no one',
    store.agent_origins(str(BRAIN)).get(plan['agent_key']) == 'pack:' + TEAM,
)
uninstall(TEAM)
install(TEAM_ZIP)
check(
    'and indeed it asks no one',
    agent('plan')['status'] == 'active' and agent('review')['status'] == 'active',
)

# ---- 5. only an untouched pack file counts as belonging to the pack ------------------------
slug_to_pack = pack_vault.agent_packs(str(BRAIN))
check(
    'pack files map to their pack',
    slug_to_pack.get('plan') == TEAM and slug_to_pack.get('clean') == TEAM,
    slug_to_pack,
)
plan_file = AGENTS / 'plan.md'
plan_file.write_text(
    plan_file.read_text(encoding='utf-8') + '\nMy own extra instruction.\n', encoding='utf-8'
)
check(
    'once the owner edits a pack file it is the owner file',
    'plan' not in pack_vault.agent_packs(str(BRAIN)),
)
partners()
check(
    'and the recorded origin is dropped', plan['agent_key'] not in store.agent_origins(str(BRAIN))
)
check(
    'a brain without any of the pack files maps nothing',
    pack_vault.agent_packs(tempfile.mkdtemp(prefix='naota-pack-auto-other-')) == {},
)
check(
    'sync returns the changes it made',
    agent_presence.sync(store, str(BRAIN), [slug for slug in partners()])
    == {'missing': [], 'restored': []},
)

# ---- 6. wiring in the sources ---------------------------------------------------------------
api_source = (SERVER / 'resonance_api.py').read_text(encoding='utf-8')
routes_source = (SERVER / 'routes' / 'packs.py').read_text(encoding='utf-8')
check(
    'the Auto list runs through the single sync',
    'agent_presence.sync(store, root, on_disk, pack_by_slug)' in api_source,
)
# A pack may sit in several brains since 16/11/2026, so each brain is synced before and after.
UNINSTALL_ORDER = 'for root in roots:\n            await _agents_changed(root)\n        result = await pack_install.go('
check(
    'uninstall stores origins BEFORE the files are removed and syncs afterwards',
    routes_source.index(UNINSTALL_ORDER) > 0
    and routes_source.count('await _agents_changed(root)') == 4,
)

if failures:
    raise SystemExit(f'FAIL - test_pack_reinstall_auto: {len(failures)}: {failures}')
print('PASS test_pack_reinstall_auto')
