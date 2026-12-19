"""The owner's own task store (the "Mine" tab of the Tasks page).

What it must do:
  - create and update clean their fields: bad dates, times, repeats and colours are dropped, never
    stored;
  - a one-off task is ticked and unticked as a whole, a repeating one per date in done_dates, with
    who ticked it;
  - delete hands the task back and restore puts it back (undo); move writes the target first and
    copy gets a new id;
  - projects are created, renamed, recoloured, pinned and deleted (their tasks stay, without a
    project);
  - the HTTP routes answer through FastAPI.

Run:
    python tests/python/test_my_tasks_0423.py
"""

import _paths  # noqa: E402,F401  (puts server/ on sys.path, see tests/python/_paths.py)

import json
import tempfile
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import my_tasks  # noqa: E402

failed = []
BRAINS = {
    name: Path(tempfile.mkdtemp(prefix=f'naota-my-{tag}-'))
    for name, tag in (('brain', 'a'), ('other', 'b'))
}


def check(label, passed):
    print(f'{"ok   " if passed else "FAIL "}{label}')
    if not passed:
        failed.append(label)


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


store = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda name: str(BRAINS.get(name, BRAINS['brain'])), atomic_write_text=write_file
    )
)


def tasks_in(brain='brain'):
    return store.load(brain)['tasks']


def ids_in(brain='brain'):
    return [task['id'] for task in tasks_in(brain)]


def find(task_id, brain='brain'):
    return next(task for task in tasks_in(brain) if task['id'] == task_id)


created = store.create(
    'brain',
    {
        'title': '  Call Lan about the wholesale order  ',
        'date': '2026-10-30',
        'time': '14:00',
        'project': 'p_x',
        'repeat': {'unit': 'fortnight'},
    },
)
call_lan = created['task']
check('create answers ok with an id', created['ok'] and call_lan['id'].startswith('m_'))
check('the title is trimmed', call_lan['title'] == 'Call Lan about the wholesale order')
check('date and time are kept', (call_lan['date'], call_lan['time']) == ('2026-10-30', '14:00'))
check('an unknown repeat unit is dropped', call_lan['repeat'] is None)
check('a blank title is refused', not store.create('brain', {'title': '  '})['ok'])
messy = store.create('brain', {'title': 'x', 'date': '30/10/2026', 'time': '25:99'})['task']
check('a bad date and time are dropped', messy['date'] is None and messy['time'] == '')

edited = store.update(
    'brain',
    {
        'id': call_lan['id'],
        'time': '15:30',
        'notes': 'bring the price list',
        'subs': [{'t': 'price list'}, {'t': ' '}],
    },
)
check(
    'update changes only what is sent',
    edited['ok'] and (edited['task']['time'], edited['task']['date']) == ('15:30', '2026-10-30'),
)
check('empty steps are dropped', [step['t'] for step in edited['task']['subs']] == ['price list'])
check(
    'updating an unknown id fails', not store.update('brain', {'id': 'm_nope', 'title': 'y'})['ok']
)

ticked = store.check('brain', call_lan['id'])['task']
check('a one-off task is ticked as a whole', ticked['status'] == 'done' and ticked['done_at'] > 0)
unticked = store.check('brain', call_lan['id'], done=False)['task']
check('and unticked', (unticked['status'], unticked['done_at']) == ('open', 0))

reading = store.create(
    'brain',
    {
        'title': 'Read 30 minutes',
        'date': '2026-10-01',
        'time': '21:00',
        'repeat': {'unit': 'week', 'n': 1, 'days': [2, 4, 9, 'x', 6]},
    },
)['task']
check(
    'a weekly repeat keeps only real weekdays',
    reading['repeat'] == {'unit': 'week', 'n': 1, 'days': [2, 4, 6]},
)
store.check('brain', reading['id'], '2026-10-29', 'naota')
store.check('brain', reading['id'], '2026-10-27')
done_dates = find(reading['id'])['done_dates']
check(
    'a repeating task records each date and who ticked it',
    (done_dates['2026-10-29']['by'], done_dates['2026-10-27']['by']) == ('naota', 'me'),
)
check('a repeating task stays open', find(reading['id'])['status'] == 'open')
store.check('brain', reading['id'], '2026-10-27', done=False)
check(
    'unticking one date removes only that date',
    list(tasks_in()[-1]['done_dates']) == ['2026-10-29'],
)

habit = store.create('brain', {'title': 'Exercise', 'habit': {'remind': 'time', 'at': '07:00'}})[
    'task'
]
check(
    'a habit with no repeat repeats every day',
    habit['repeat'] == {'unit': 'day', 'n': 1} and habit['habit']['at'] == '07:00',
)

removed = store.delete('brain', call_lan['id'])
check('delete hands the task back', removed['ok'] and removed['task']['id'] == call_lan['id'])
check('the task is gone', call_lan['id'] not in ids_in())
store.restore('brain', removed['task'])
check('restore puts it back once', ids_in().count(call_lan['id']) == 1)
store.restore('brain', removed['task'])
check('restoring twice does not duplicate', ids_in().count(call_lan['id']) == 1)

copied = store.move('brain', 'other', reading['id'], copy=True)
check(
    'a copy to another brain gets a new id and the source stays',
    copied['ok'] and copied['task']['id'] != reading['id'] and reading['id'] in ids_in(),
)
moved = store.move('brain', 'other', call_lan['id'])
check(
    'a move to another brain removes it here and drops the project',
    moved['ok']
    and moved['task']['project'] == ''
    and call_lan['id'] not in ids_in()
    and call_lan['id'] in ids_in('other'),
)
check('a move to the same brain is refused', not store.move('brain', 'brain', reading['id'])['ok'])

made = store.project('brain', {'name': 'Wholesale', 'color': '#22C55E'})
project_id = made['project']['id']
check(
    'a project is created with a lower-case colour',
    made['ok'] and made['project']['color'] == '#22c55e',
)
renamed = store.project(
    'brain', {'id': project_id, 'name': 'Wholesale shop', 'color': 'red', 'pinned': True}
)['project']
check(
    'a project is renamed and pinned, a bad colour ignored',
    (renamed['name'], renamed['color'], renamed['pinned']) == ('Wholesale shop', '#22c55e', True)
    and renamed['pinned'] is True,
)
store.update('brain', {'id': reading['id'], 'project': project_id})
dropped = store.project_delete('brain', project_id)
check(
    'deleting a project keeps its tasks, without the project',
    dropped['ok'] and dropped['tasks'] == [reading['id']] and find(reading['id'])['project'] == '',
)

saved_file = BRAINS['brain'] / 'Naota' / 'my-tasks.json'
check(
    'the store is a JSON file in the brain',
    json.loads(saved_file.read_text(encoding='utf-8'))['rev'] > 0,
)

app = FastAPI()
app.include_router(store.router)
http = TestClient(app)
posted = http.post(
    '/my-tasks', json={'brain': 'brain', 'title': 'From HTTP', 'date': '2026-11-02'}
).json()
check('POST /my-tasks creates', posted['ok'] and posted['task']['date'] == '2026-11-02')
listing = http.get('/my-tasks', params={'brain': 'brain'}).json()
check(
    'GET /my-tasks lists tasks and projects',
    listing['ok']
    and 'projects' in listing
    and any(task['title'] == 'From HTTP' for task in listing['tasks']),
)
done = http.post('/my-tasks/check', json={'brain': 'brain', 'id': posted['task']['id']}).json()
check('POST /my-tasks/check', done['ok'] and done['task']['status'] == 'done')

print(f'\n{len(failed)} failed' if failed else '\nall passed')
raise SystemExit(1 if failed else 0)
