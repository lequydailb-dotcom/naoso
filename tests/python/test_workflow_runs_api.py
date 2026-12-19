"""Run history recorded inside execute_workflow, and the routes that read it back.

    python tests/run.py workflow_runs_api

No real engine: fake generators emit the same event sequences execute_workflow produces.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-wfapi-')
# TestClient sends "Host: testserver", which the default web_security.py allowlist
# (localhost, 127.0.0.1, ::1) does not contain. With no password set, the DNS-rebinding
# middleware would answer 403 before any route runs. The fake host is allowed for this test
# process only; real behaviour is unchanged.
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'

import main  # noqa: E402
import workflow_runs  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


RESEARCHER = 'Nhà nghiên cứu'
WRITER = 'Người viết'


async def two_steps_done():
    yield {'type': 'start', 'workflow': 'Viết bài', 'steps': 2}
    yield {'type': 'step_start', 'i': 0, 'agent': RESEARCHER, 'task': 'tìm'}
    yield {'type': 'step_text', 'i': 0, 'content': '...'}
    yield {'type': 'step_done', 'i': 0, 'agent': RESEARCHER, 'output': 'dữ liệu', 'verified': None}
    yield {'type': 'step_start', 'i': 1, 'agent': WRITER, 'task': 'viết'}
    yield {'type': 'step_done', 'i': 1, 'agent': WRITER, 'output': 'bài xong', 'verified': True}
    yield {'type': 'done', 'result': 'bài xong'}


async def one_step_fails():
    yield {'type': 'start', 'workflow': 'Viết bài', 'steps': 1}
    yield {'type': 'step_start', 'i': 0, 'agent': 'A', 'task': 't'}
    yield {'type': 'step_error', 'i': 0, 'content': 'engine chết'}
    yield {'type': 'error', 'content': 'dừng vì lỗi'}


async def waits_for_approval():
    yield {'type': 'start', 'workflow': 'Đăng bài', 'steps': 2}
    yield {
        'type': 'wait_user',
        'node': 'dang',
        'prompt': 'duyệt đăng?',
        'task_id': 'tk1',
        'code': 'AB12',
    }


store = workflow_runs.get_store()

# The route normalises the brain with _brain_key(brain) before touching the store, and main.py
# hands _ghi_lich_su an already normalised brain. Calling _ghi_lich_su directly therefore needs
# the key computed here, while the routes get the raw "/b" and normalise it themselves. Both
# paths have to land on the same string or the comparison below means nothing.
BRAIN_KEY = main._brain_key('/b')


def record_run(events, slug, name, source='web', session_id='', **extra):
    """Pass `events` through the history recorder and return everything it yields."""
    recorder = main._ghi_lich_su(
        events,
        brain=BRAIN_KEY,
        slug=slug,
        name=name,
        input=extra.pop('input', ''),
        source=source,
        session_id=session_id,
        **extra,
    )

    async def drain():
        return [event async for event in recorder]

    return asyncio.run(drain())


seen = record_run(two_steps_done(), 'viet-bai', 'Viết bài', session_id='s1', input='chủ đề')
expect(
    'start gains a run_id and the other events pass through untouched',
    seen[0]['type'] == 'start'
    and seen[0].get('run_id')
    and [event['type'] for event in seen[1:]]
    == ['step_start', 'step_text', 'step_done', 'step_start', 'step_done', 'done'],
)
stored = store.lay(seen[0]['run_id'])
expect(
    'the stored run is done with both steps',
    stored['status'] == 'done'
    and stored['output'] == 'bài xong'
    and [step['agent'] for step in stored['steps']] == [RESEARCHER, WRITER]
    and stored['steps'][1]['verified'] is True,
)

seen = record_run(one_step_fails(), 'viet-bai', 'Viết bài', source='kanban')
stored = store.lay(seen[0]['run_id'])
expect(
    'a failed run is stored as error with the step error and source',
    stored['status'] == 'error'
    and stored['error'] == 'dừng vì lỗi'
    and stored['steps'][0]['error'] == 'engine chết'
    and stored['source'] == 'kanban',
)

seen = record_run(waits_for_approval(), 'dang-bai', 'Đăng bài', session_id='s2')
waiting = store.lay(seen[0]['run_id'])
expect(
    'a run waiting for approval keeps its task id',
    waiting['status'] == 'waiting' and waiting['task_id'] == 'tk1',
)

# Resuming with the old run_id updates that record instead of adding a new one.
count_before = len(store.gan_nhat(BRAIN_KEY))
record_run(two_steps_done(), 'dang-bai', 'Đăng bài', session_id='s2', run_id=waiting['id'])
expect(
    'resuming updates the existing record',
    len(store.gan_nhat(BRAIN_KEY)) == count_before and store.lay(waiting['id'])['status'] == 'done',
)


# The client goes away mid-run: the record must not be left running.
async def close_after_first_event():
    recorder = main._ghi_lich_su(
        two_steps_done(),
        brain=BRAIN_KEY,
        slug='viet-bai',
        name='Viết bài',
        input='',
        source='web',
        session_id='s3',
    )
    first = await recorder.__anext__()
    await recorder.aclose()
    return first['run_id']


abandoned_id = asyncio.run(close_after_first_event())
expect('closing early marks the run as error', store.lay(abandoned_id)['status'] == 'error')

# The read routes.
client = TestClient(main.app)
# Four records exist by now: viet-bai done, viet-bai error, dang-bai (waiting, resumed to done,
# still a single record) and viet-bai closed early. limit=5 only shows nothing is dropped when
# fewer runs than the limit exist; it is not meant to return five.
listed = client.get('/workflows/runs', params={'brain': '/b', 'limit': 5}).json()['runs']
expect(
    'GET /workflows/runs returns the short list',
    len(listed) == 4 and 'output_tom_tat' in listed[0] and 'output' not in listed[0],
)
by_slug = client.get('/workflows/runs', params={'brain': '/b', 'slug': 'dang-bai'}).json()['runs']
expect(
    'GET /workflows/runs filters by slug',
    all(run['slug'] == 'dang-bai' for run in by_slug) and by_slug,
)
detail = client.get(f"/workflows/runs/{listed[0]['id']}").json()
expect(
    'GET /workflows/runs/{id} returns the full record',
    detail['id'] == listed[0]['id'] and 'output' in detail and 'steps' in detail,
)
expect(
    'GET /workflows/runs/{id} answers 404 for an unknown id',
    client.get('/workflows/runs/khong-co').status_code == 404,
)

print('\nFAIL:' if failed_labels else '\nOK - workflow_runs_api', failed_labels or '')
sys.exit(1 if failed_labels else 0)
