"""The workflow run history store (server/workflow_runs.py).

    python tests/run.py workflow_runs

Why the store exists: pressing Run on the Workflows page used to stream the result into a
temporary drawer that vanished once closed, so asking Naota how the last run went found nothing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-wfruns-')

import workflow_runs  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def ids(runs):
    return [run['id'] for run in runs]


store = workflow_runs.get_store()
BRAIN = '/b1'

# Starting a run hands back an id and marks it running.
first_id = store.bat_dau(
    brain=BRAIN, slug='viet-bai', name='Viết bài', input='chủ đề A', source='web', session_id='s1'
)
record = store.lay(first_id)
expect(
    'a new run gets an id and the running status', bool(first_id) and record['status'] == 'running'
)
expect(
    'the input, source, session and name are stored',
    (record['input'], record['source'], record['session_id'], record['name'])
    == ('chủ đề A', 'web', 's1', 'Viết bài'),
)

# Step writes: the first call creates the step, later calls with the same index update it.
store.ghi_buoc(first_id, 0, agent='Nhà nghiên cứu', task='tìm hiểu')
store.ghi_buoc(first_id, 0, output='kết quả bước 0', verified=True)
store.ghi_buoc(first_id, 1, agent='Người viết', task='viết', error='hết hạn')
steps = store.lay(first_id)['steps']
expect(
    'writes to one step index are merged into that step',
    len(steps) == 2
    and steps[0]['agent'] == 'Nhà nghiên cứu'
    and steps[0]['output'] == 'kết quả bước 0'
    and steps[0]['verified'] is True,
)
expect("a step's error is kept", steps[1]['error'] == 'hết hạn')

# Finishing stores the status, the output and a finish time.
store.ket_thuc(first_id, 'done', output='bài hoàn chỉnh')
record = store.lay(first_id)
expect(
    'a finished run is done, has its output and a finish time',
    record['status'] == 'done'
    and record['output'] == 'bài hoàn chỉnh'
    and record['finished_at'] > 0,
)

# Length caps: input 4000, step task 2000, step output 4000, final output 20000.
long_id = store.bat_dau(
    brain=BRAIN, slug='viet-bai', name='Viết bài', input='x' * 9000, source='kanban'
)
store.ghi_buoc(long_id, 0, task='t' * 5000, output='o' * 9000)
store.ket_thuc(long_id, 'error', output='k' * 30000, error='lỗi thật')
long_record = store.lay(long_id)
long_step = long_record['steps'][0]
expect('the input is capped at 4000 chars', len(long_record['input']) == 4000)
expect(
    'a step task is capped at 2000 and its output at 4000',
    len(long_step['task']) == 2000 and len(long_step['output']) == 4000,
)
expect(
    'the final output is capped at 20000 and the error kept',
    len(long_record['output']) == 20000 and long_record['error'] == 'lỗi thật',
)

# gan_nhat: newest first, filters by slug, session and status, honours the limit.
news_id = store.bat_dau(
    brain=BRAIN, slug='ban-tin', name='Bản tin', input='', source='web', session_id='s2'
)
recent = store.gan_nhat(BRAIN)
expect('recent runs come newest first', ids(recent) == [news_id, long_id, first_id])
expect('they can be filtered by slug', ids(store.gan_nhat(BRAIN, slug='ban-tin')) == [news_id])
expect(
    'or by session and status together',
    ids(store.gan_nhat(BRAIN, session_id='s1', status='done')) == [first_id],
)
expect('the limit is respected', len(store.gan_nhat(BRAIN, limit=2)) == 2)
expect('another brain has no runs', store.gan_nhat('/khac') == [])
expect(
    'the list carries a 200-char summary instead of the full output',
    'output_tom_tat' in recent[1]
    and 'output' not in recent[1]
    and len(recent[1]['output_tom_tat']) == 200,
)

# Counting per session, lookup by task, newest timestamp per slug.
expect(
    'runs are counted per session',
    store.dem_theo_phien('s1') == 1 and store.dem_theo_phien('s9') == 0,
)
store.ket_thuc(news_id, 'waiting', task_id='task-77')
expect(
    'a waiting run is found by its task id, an unknown task finds nothing',
    (store.tim_theo_task('task-77') or {}).get('id') == news_id
    and store.tim_theo_task('khong-co') is None,
)
latest = store.moc_moi_nhat_theo_slug(BRAIN)
expect(
    'the newest timestamp is reported for each slug',
    set(latest) == {'viet-bai', 'ban-tin'} and latest['ban-tin'] >= latest['viet-bai'],
)

# Every status has a Vietnamese label.
expect(
    'each status has a label',
    set(workflow_runs.NHAN_TRANG_THAI) == set(workflow_runs.TRANG_THAI),
)

print('\nFAIL:' if failed_labels else '\nOK - workflow_runs', failed_labels or '')
sys.exit(1 if failed_labels else 0)
