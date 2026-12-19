"""Batched reads (performance stage 2): POST /batch serves many dashboard reads in
a single round trip.

Opening a page or switching chats took seconds through the Cloudflare tunnel,
because each step of the app fired its reads in 3 to 5 waves. The dashboard now
learns which reads go together and sends them as one request
(dashboard/fetch-gop.js); this route replays them through the app itself and
streams every answer back the moment it is ready.

  1. Only plain reads are run: GETs with side effects, forced refreshes, unknown paths and /batch itself are dropped; 40 at most.
  2. The server allow-list and the dashboard one (BATCH_RE in fetch-gop.js) accept the same paths.
  3. Each allowed read gets exactly the answer a direct GET would give, sent as server-sent events.
  4. The route sits behind the auth guard like every other one: no session, no answers.
  5. A read that hangs is cut at SUB_TIMEOUT_S and the stream still ends (httpx's own timeout does nothing over
     ASGITransport; a customer reported the Partners chat box stayed locked after an update).
  6. Behind a reverse proxy a batched read sees the same X-Forwarded-Proto/Host as a direct GET, so /messenger/setup
     reports https and the Facebook sign-in button is not locked. X-Forwarded-For is never forwarded.

    python tests/run.py read_batch"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

state_dir = tempfile.mkdtemp(prefix='naota-read-batch-')
os.environ['NAOTA_STATE_DIR'] = state_dir
os.environ['NAOTA_SESSIONS_DB'] = str(Path(state_dir) / 'sessions.db')
os.environ['BRAINS_DIR'] = str(Path(state_dir) / 'brains')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import read_batch  # noqa: E402

failures = []


def check(label, passed, note=''):
    detail = f'  [{str(note)[:300]}]' if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


# ---- 1. Which paths may be batched ----
PLAIN_READS = [
    '/settings',
    '/skills?brain=brain',
    '/sessions/3292f379b17b41ffa56591518c3b4e85?limit=30&tools=0',
    '/sessions/3292f379b17b41ffa56591518c3b4e85/meta',
    '/background?brain=brain&chat_id=web%3Aabc',
    '/telegram/status',
    '/agents/naota-core/pulse?brain=brain',
    '/usage/summary?period=this_month&refresh=0',
]
REJECTED = [
    '/workflows/run?slug=x',
    '/workflows/resume',
    '/claude/status?refresh=1',
    '/usage/summary?refresh=true',
    '/batch',
    '/static/app.js',
    '/files/raw?path=x',
    '/files/read?path=x',
    '/sessions/../settings',
    'settings',
    '/sessions/search?q=x',
    '/hub/mcp',
    '/settings#x',
    '/' + 'a' * 700,
    None,
    5,
]
for path in PLAIN_READS:
    check(f'a plain read may run: {path}', read_batch.allowed(path))
for path in REJECTED:
    check(f'left out: {str(path)[:40]}', not read_batch.allowed(path))

oversized = ['/settings'] * 3 + [f'/sessions/{n:032x}' for n in range(60)]
kept = read_batch.clean_paths(oversized)
check(
    'duplicates go and at most 40 paths are read',
    kept.count('/settings') == 1 and len(kept) <= read_batch.BATCH_MAX,
)
check(
    'a body that is not a list reads nothing',
    read_batch.clean_paths('x') == [] and read_batch.clean_paths(None) == [],
)


# ---- 2. The dashboard and the server agree on the list ----
def expand_pattern(pattern):
    """Turn one ALLOWED_PATHS regex into concrete paths: one per `(a|b)` branch,
    with the wildcards replaced by sample values."""
    group = re.search(r'\(([^()]*)\)', pattern)
    if group:
        paths = []
        for branch in group.group(1).split('|'):
            paths += expand_pattern(pattern[: group.start()] + branch + pattern[group.end() :])
        return paths
    sample = pattern.replace('[^/?]+', 'naota-core').replace('[0-9a-z]{8,64}', '3292f379b17b41ff')
    return ['/' + sample]


probe_paths = []
for pattern in read_batch.ALLOWED_PATHS:
    for path in expand_pattern(pattern):
        probe_paths += [path, path + '?brain=brain']
probe_paths += [p for p in REJECTED if isinstance(p, str)]
probe_paths += ['/version', '/provider/models?provider=x', '/chat/suggest']

# The dashboard first normalises a path the way the browser will send it ("/a/../b"
# becomes "/b"), so the comparison uses whatever it hands back.
NODE_SNIPPET = (
    'const g=require(process.argv[1]);const ps=JSON.parse(process.argv[2]);'
    "console.log(JSON.stringify(ps.map(p=>g.batchPath(p,undefined,'https://j.x'))));"
)
node = subprocess.run(
    ['node', '-e', NODE_SNIPPET, str(ROOT / 'dashboard' / 'fetch-gop.js'), json.dumps(probe_paths)],
    capture_output=True,
    text=True,
    encoding='utf-8',
)
try:
    dashboard_paths = json.loads(node.stdout.strip())
except Exception:
    dashboard_paths = []
disagreements = [
    path
    for path, normalised in zip(probe_paths, dashboard_paths)
    if bool(normalised) != read_batch.allowed(normalised or path)
]
check(
    'the dashboard batches exactly the reads the server runs',
    len(dashboard_paths) == len(probe_paths) and not disagreements,
    disagreements or node.stderr[-300:],
)

# ---- 3. The route itself ----
from fastapi.testclient import TestClient  # noqa: E402
import config as cfgmod  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)


def answers_by_path(stream_text):
    """Parse the SSE body into {path: event}."""
    answers = {}
    for block in stream_text.split('\n\n'):
        if block.startswith('data: '):
            event = json.loads(block[6:])
            answers[event['p']] = event
    return answers


def post_batch(paths, **kwargs):
    return client.post('/batch', json={'paths': paths}, **kwargs)


response = post_batch(
    ['/settings', '/brains', '/config', '/workflows/run?slug=x', '/claude/status?refresh=1']
)
answers = answers_by_path(response.text)
check(
    'the route streams server-sent events',
    response.status_code == 200
    and response.headers.get('content-type', '').startswith('text/event-stream'),
    response.headers,
)
check(
    'every allowed read is answered',
    set(answers) == {'/settings', '/brains', '/config'},
    list(answers),
)
check(
    'each answer is exactly what a direct GET answers',
    all(
        answers[path]['s'] == 200 and json.loads(answers[path]['b']) == client.get(path).json()
        for path in answers
    ),
)
check(
    'its content type comes along',
    all(answers[path]['t'].startswith('application/json') for path in answers),
)
not_json = client.post('/batch', content=b'x', headers={'content-type': 'application/json'})
check('a body that is not JSON is refused', not_json.status_code == 400)
check('nothing allowed: an empty stream', post_batch(['/workflows/run']).text == '')

# ---- 4. The auth guard applies ----
real_gate_active = cfgmod.gate_active
cfgmod.gate_active = lambda: True
try:
    response = post_batch(['/settings'])
    check(
        'without a session the batch is refused like any route',
        response.status_code == 401 and 'workspace_name' not in response.text,
        response.status_code,
    )
finally:
    cfgmod.gate_active = real_gate_active


# ---- 5. A read that hangs forever ----
async def hangs_for_an_hour():
    await asyncio.sleep(3600)
    return {}


main.app.add_api_route('/batch-test-hang', hangs_for_an_hour, methods=['GET'])
real_allow_re, real_sub_timeout = read_batch._ALLOWED, read_batch.SUB_TIMEOUT_S
read_batch._ALLOWED = re.compile(r'^/(settings|batch-test-hang)(\?[^#]*)?$')
read_batch.SUB_TIMEOUT_S = 0.5
try:
    started = time.monotonic()
    response = post_batch(['/settings', '/batch-test-hang'])
    elapsed = time.monotonic() - started
    answers = answers_by_path(response.text)
    check('a read that never finishes is cut and the stream ends', elapsed < 5, round(elapsed, 1))
    check(
        'the quick read is still answered, the stuck one is left out',
        set(answers) == {'/settings'},
        list(answers),
    )
finally:
    read_batch._ALLOWED, read_batch.SUB_TIMEOUT_S = real_allow_re, real_sub_timeout
check(
    "the cut is a real wait_for, not httpx's timeout",
    'asyncio.wait_for(sub.get(path), SUB_TIMEOUT_S)'
    in (ROOT / 'server' / 'read_batch.py').read_text(encoding='utf-8'),
)

# ---- 6. Behind a reverse proxy ----
PROXY_HEADERS = {'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'naota.example.com'}
MESSENGER_SETUP = '/messenger/setup?brain=brain'
THREADS_SETUP = '/threads/setup?brain=brain'
direct = client.get(MESSENGER_SETUP, headers=PROXY_HEADERS).json()
answers = answers_by_path(post_batch([MESSENGER_SETUP, THREADS_SETUP], headers=PROXY_HEADERS).text)


def batched_json(path):
    return json.loads(answers.get(path, {}).get('b') or '{}')


messenger = batched_json(MESSENGER_SETUP)
threads = batched_json(THREADS_SETUP)
check(
    'a direct GET behind the proxy answers https',
    direct.get('https') is True,
    direct.get('webhook_url'),
)
check(
    'the batched /messenger/setup answers https too',
    messenger.get('https') is True,
    messenger.get('webhook_url'),
)
check(
    'its webhook address is the public one',
    str(messenger.get('webhook_url') or '').startswith('https://naota.example.com/'),
    messenger.get('webhook_url'),
)
check('the batched answer equals the direct one', messenger == direct)
threads_dump = json.dumps(threads)
check(
    'the batched /threads/setup builds https addresses',
    'http://' not in threads_dump and 'https://naota.example.com' in threads_dump,
    threads,
)
check('X-Forwarded-For is still not passed on', 'x-forwarded-for' not in read_batch._FORWARD)

main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'the route is registered at the end of main.py',
    main_src.rstrip().endswith('return await read_batch.handle(app, request)'),
)
for relative in ('server/read_batch.py', 'tests/python/test_read_batch.py'):
    text = (ROOT / relative).read_text(encoding='utf-8')
    check(f'{relative} has no long dash', chr(0x2014) not in text and chr(0x2013) not in text)

print()
print(('FAIL - ' + str(len(failures)) + ' check(s)') if failures else 'PASS - test_read_batch')
raise SystemExit(1 if failures else 0)
