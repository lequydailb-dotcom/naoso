"""Background chat jobs: POST /chat/jobs starts a /chat turn, GET /chat/jobs/{id} collects it.

    python tests/run.py chat_jobs        (offline; the engine turn is a fake)

Why the routes exist: a serverless caller is billed for every second `/chat` keeps the request
open, and if the connection drops it loses an answer Naota had already produced. Everything below
goes through the real routes and the real login middleware; only `_cli_turn` is replaced.
  1. Validation runs before a job starts and gives the same 400s as /chat; /chat still works.
  2. A new job returns its id straight away, reads `running`, and later `done` with the /chat body.
  3. Only the token that started a job can read it. Other tokens and the signed-in owner see 404.
     When the login gate is on, the middleware notes which token made the call.
  4. A token with the `chat` scope can use /chat/jobs without a new scope.
  5. A session runs one job at a time (409), and each caller has a cap on running jobs (429).
  6. A turn that fails or crashes ends in `error` with the reason instead of hanging on `running`.
  7. After a restart a job that was running reads `error`, and finished jobs expire after the TTL.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

for env_name, prefix in (('NAOTA_STATE_DIR', 'chat-jobs'), ('BRAINS_DIR', 'chat-jobs-brains')):
    os.environ[env_name] = tempfile.mkdtemp(prefix=f'naota-{prefix}-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402
import chat_jobs  # noqa: E402
import config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(name, cond, detail=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + f'  [{detail!r}]')
    failures.append(name)


# --- the fake engine turn
# A turn blocks on an asyncio.Event keyed by its message until the test sets it, which is what
# lets the test see a job while it is still `running`. The message prefix chooses the outcome.
turn_gates = {}
turns_started = []


def gate_for(message):
    return turn_gates.setdefault(message, asyncio.Event())


async def fake_cli_turn(message, brain, session, host, progress=None, agent=None, project_id=''):
    turns_started.append(message)
    await gate_for(message).wait()
    session_key = main._cli_sess_key(session)
    if message.startswith('crash'):
        raise RuntimeError('boom')
    if message.startswith('fail'):
        return 'engine is down', session_key
    payload = {'text': 'answer to ' + message, 'files': ['exports/a.pdf'], 'ctx_path': 'compiled'}
    return payload, session_key


main._cli_turn = fake_cli_turn


def let_finish(client, message):
    """Set a turn's gate; this has to happen on the app's own event loop."""
    client.portal.call(lambda: gate_for(message).set())


def poll_until(client, job_id, headers, status, attempts=200):
    latest = {}
    for _ in range(attempts):
        latest = client.get(f'/chat/jobs/{job_id}', headers=headers).json()
        if latest.get('status') == status:
            break
        time.sleep(0.01)
    return latest


def bearer(token):
    return {'Authorization': 'Bearer ' + token}


token_a = config.create_api_token('a', scope='chat')['token']
token_b = config.create_api_token('b', scope='chat')['token']
AS_A = bearer(token_a)
AS_B = bearer(token_b)

# --- 4. the chat scope already covers the job routes
for route in ('/chat/jobs', '/chat/jobs/cj_x'):
    check(f'4. a chat token reaches {route}', config.verify_api_token(token_a, route) is not None)

# Turn the login gate on, as on a public server, so each request takes the middleware's token path.
main.cfgmod.gate_active = lambda: True
main.cfgmod.auth_enabled = lambda: True


def start(client, message, session=None, headers=None, **extra):
    form = {'message': message, **extra}
    if session is not None:
        form['session'] = session
    return client.post('/chat/jobs', data=form, headers=headers)


def status_code_of(client, job_id, headers=None):
    return client.get(f'/chat/jobs/{job_id}', headers=headers).status_code


with TestClient(main.app, base_url='http://localhost:7777') as client:
    # --- 1. requests are validated before anything runs
    resp = start(client, '   ', headers=AS_A)
    check('1. an empty message is a 400', resp.status_code == 400, resp.text)
    resp = start(client, 'hi', headers=AS_A, agent='no-such-agent')
    check('1. an unknown agent is a 400', resp.status_code == 400, resp.text)
    check('1. no turn ran for a rejected job', turns_started == [], turns_started)
    resp = start(client, 'hi')
    check('1. no token, no login: 401', resp.status_code == 401, resp.status_code)

    let_finish(client, 'sync')
    resp = client.post('/chat', data={'message': 'sync'}, headers=AS_A)
    check(
        '1. /chat still answers after the refactor',
        resp.json().get('text') == 'answer to sync',
        resp.text,
    )
    resp = client.post('/chat', data={'message': ' '}, headers=AS_A)
    check('1. /chat still answers 400 on an empty message', resp.status_code == 400, resp.text)

    # --- 2. a job is created and reads running
    resp = start(client, 'one', 's1', AS_A)
    created = resp.json()
    first_job = created.get('job_id') or ''
    check(
        '2. a job answers at once with an id',
        resp.status_code == 200 and created.get('ok') and first_job.startswith('cj_'),
        created,
    )
    state = client.get(f'/chat/jobs/{first_job}', headers=AS_A).json()
    check(
        '2. the job reads running',
        state.get('status') == 'running' and state.get('finished_at') is None,
        state,
    )
    check('2. a running job carries no answer yet', 'text' not in state, state)

    # --- 3. a job is visible only to its own token
    check('3. another token gets 404', status_code_of(client, first_job, AS_B) == 404)
    check('3. no token gets 401', status_code_of(client, first_job) == 401)
    check('3. an unknown id is a 404', status_code_of(client, 'cj_nope', AS_A) == 404)

    # --- 5. per-session and per-caller limits
    resp = start(client, 'two', 's1', AS_B)
    check('5. a second job on the same session is a 409', resp.status_code == 409, resp.text)
    resp = start(client, 'two', 's1', AS_A, agent='')
    check('5. even from the same token', resp.status_code == 409, resp.text)
    filler = [f'cap{n}' for n in range(chat_jobs.MAX_RUNNING_PER_OWNER - 1)]
    filler_ids = [start(client, name, name, AS_A).json().get('job_id') for name in filler]
    check('5. jobs on other sessions start up to the cap', all(filler_ids), filler_ids)
    resp = start(client, 'over', 'over', AS_A)
    check('5. one more running job for this token is a 429', resp.status_code == 429, resp.text)
    resp = start(client, 'b-own', 'b-own', AS_B)
    check('5. the cap is per token: another token still starts', resp.status_code == 200, resp.text)
    for name in filler + ['b-own']:
        let_finish(client, name)

    # --- 2. the first job completes
    let_finish(client, 'one')
    state = poll_until(client, first_job, AS_A, 'done')
    check('2. the job reads done', state.get('status') == 'done', state)
    check(
        '2. done carries the /chat payload',
        state.get('text') == 'answer to one'
        and state.get('session') == 'cli:s1'
        and state.get('files') == ['exports/a.pdf']
        and state.get('ctx_path') == 'compiled',
        state,
    )
    check('2. done has a finish time', isinstance(state.get('finished_at'), (int, float)), state)
    resp = start(client, 'three', 's1', AS_A)
    check(
        '5. the session takes a new job once the old one is done',
        resp.status_code == 200,
        resp.text,
    )
    let_finish(client, 'three')

    # --- 6. failing and crashing turns
    failing_job = start(client, 'fail-1', 'f1', AS_A).json()['job_id']
    crashing_job = start(client, 'crash-1', 'f2', AS_A).json()['job_id']
    let_finish(client, 'fail-1')
    let_finish(client, 'crash-1')
    state = poll_until(client, failing_job, AS_A, 'error')
    check(
        '6. a failed turn reads error with the reason',
        state.get('status') == 'error' and state.get('error') == 'engine is down',
        state,
    )
    state = poll_until(client, crashing_job, AS_A, 'error')
    check(
        '6. a crash reads error with the exception',
        'RuntimeError: boom' in str(state.get('error')),
        state,
    )

    # --- 3. jobs the owner starts with no token at all
    main.cfgmod.gate_active = lambda: False  # no login on this server, so the caller is the owner
    resp = start(client, 'mine', 'mine')
    owner_job = resp.json().get('job_id')
    check('3. the owner starts a job without a token', bool(owner_job), resp.text)
    check("3. a token cannot read the owner's job", status_code_of(client, owner_job, AS_A) == 404)
    check("3. the owner cannot read a token's job", status_code_of(client, first_job) == 404)
    own_read = client.get(f'/chat/jobs/{first_job}', headers=AS_A).json()
    check('3. with no gate the token still reads its own job', own_read.get('status') == 'done')
    let_finish(client, 'mine')
    main.cfgmod.gate_active = lambda: True


# --- 7. what a fresh process makes of the saved job file
def saved_job(lane, status, age, finished_age=None, text=None):
    started = time.time() - age
    job = {
        'owner': 'owner',
        'lane': lane,
        'status': status,
        'boot': 'old-process',
        'created_at': started,
        'finished_at': None if finished_age is None else time.time() - finished_age,
    }
    if text is not None:
        job['result'] = {'text': text}
    return job


ttl = chat_jobs.JOB_TTL
jobs_file = Path(tempfile.mkdtemp(prefix='naota-chat-jobs-store-')) / 'chat_jobs.json'
saved = {
    'cj_cut': saved_job('cli:x', 'running', 60),
    'cj_old': saved_job('cli:y', 'done', ttl + 100, ttl + 50, 'stale'),
    'cj_new': saved_job('cli:z', 'done', 100, 50, 'fresh'),
}
jobs_file.write_text(json.dumps(saved), encoding='utf-8')
reloaded = chat_jobs.ChatJobs(jobs_file)
interrupted = reloaded.get('owner', 'cj_cut')
check(
    '7. a job cut off by a restart reads error',
    interrupted
    and interrupted['status'] == 'error'
    and interrupted['error'] == chat_jobs.RESTART_ERROR,
    interrupted,
)
check('7. an expired job is gone', reloaded.get('owner', 'cj_old') is None)
check(
    '7. a recent finished job survives a restart',
    (reloaded.get('owner', 'cj_new') or {}).get('text') == 'fresh',
)
check(
    '7. the expired job was dropped from the file',
    'cj_old' not in json.loads(jobs_file.read_text(encoding='utf-8')),
)

if failures:
    print(f'\n{len(failures)} FAILED')
    sys.exit(1)
print('\nall ok')
