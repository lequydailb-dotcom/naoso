"""The two meters behind the token savings stay honest (2026-11-17).

Run with `python tests/run.py token_measurement_tools` (no network: a fake Naota on localhost).

tools/token_bench.py and tools/quality_eval.py are how the owner sees "before and after" for a
saving. A meter that breaks quietly reports a saving that does not exist, so:
  1. quality_eval scores key facts ignoring accents and case, catches banned strings, adds up the
     tokens a task wrote to usage-events.jsonl, and `compare` flags a task whose coverage dropped
     (exit 1) while passing an unchanged one (exit 0).
  2. token_bench's loop scenarios really run the engine: re-reading saves characters, and the
     scenario whose data changes between two identical calls hands out no reference at all.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import importlib.util
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

fails = []
DASH = '\u2014'


def check(name, ok, extra=None):
    shown = '' if ok or extra is None else f'  [{extra}]'
    print(('ok   ' if ok else 'FAIL ') + name + shown)
    if not ok:
        fails.append(name)


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'tools' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


qe = load_tool('quality_eval')

# ───────────────────────── 1. scoring ─────────────────────────
scored = qe.score(
    'Đơn hàng tuần này: 12 đơn, doanh thu 3 triệu',
    [['don hang'], ['doanh thu', 'revenue'], ['lợi nhuận']],
    [DASH],
)
check(
    'key facts match without accents or case',
    scored['coverage'] == round(2 / 3, 3) and scored['missing'] == ['lợi nhuận'],
    scored,
)
check('a banned string is reported', qe.score(f'a {DASH} b', [], [DASH])['violations'] == [DASH])
check('no key facts means full coverage', qe.score('anything', [], [])['coverage'] == 1.0)
sample_text = (ROOT / 'tools/eval/sample_set.json').read_text(encoding='utf-8')
check(
    'the sample set loads and has no literal banned dash',
    json.loads(sample_text)['tasks'] and DASH not in sample_text,
)

# ───────────────────────── 2. a run against a fake Naota ─────────────────────────
STATE = Path(tempfile.mkdtemp(prefix='naota-qe-'))
EVENTS = STATE / 'usage-events.jsonl'
# Activity from before the run: it must not be counted.
EVENTS.write_text(json.dumps({'in': 999, 'out': 9}) + '\n', encoding='utf-8')
REPLIES = {'good': 'Doanh thu tuần này 3 triệu, 12 đơn hàng.', 'bad': 'Mình chưa rõ.'}
reply_kind = {'answer': 'good'}
requests = []  # (path, Authorization header, form fields)


class FakeNaota(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _form(self):
        body = self.rfile.read(int(self.headers['Content-Length'])).decode()
        return {key: values[0] for key, values in parse_qs(body).items()}

    def do_POST(self):
        form = self._form()
        requests.append((self.path, self.headers.get('Authorization'), form))
        # The turn records its own usage, the way Naota writes it.
        with EVENTS.open('a', encoding='utf-8') as log:
            log.write(json.dumps({'in': 1200, 'out': 80}) + '\n')
        payload = {
            'ok': True,
            'text': REPLIES[reply_kind['answer']],
            'session': form.get('session'),
        }
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


server = ThreadingHTTPServer(('127.0.0.1', 0), FakeNaota)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE_URL = f'http://127.0.0.1:{server.server_address[1]}'
TASK_SET = STATE / 'set.json'
sales_task = {
    'id': 'sales',
    'ask': 'Tuần này bán sao?',
    'must': [['doanh thu'], ['don']],
    'must_not': [DASH],
}
TASK_SET.write_text(json.dumps({'tasks': [sales_task]}), encoding='utf-8')
before, after = STATE / 'before.json', STATE / 'after.json'


def evaluate(out_file, *extra):
    argv = ['run', '--set', str(TASK_SET), '--url', BASE_URL, '--token', 'jvs_test']
    argv += ['--state-dir', str(STATE), *extra, '--out', str(out_file)]
    return qe.main(argv)


exit_code = evaluate(before, '--repeat', '2')
baseline = json.loads(before.read_text(encoding='utf-8'))['tasks'][0]
check(
    'run: asks /chat with the token, one fresh session per try',
    exit_code == 0
    and [r[0] for r in requests] == ['/chat', '/chat']
    and requests[0][1] == 'Bearer jvs_test'
    and requests[0][2]['session'] != requests[1][2]['session'],
    requests,
)
check('run: coverage of a good answer is full', baseline['coverage'] == 1.0, baseline)
check(
    'run: tokens are only those the task added',
    baseline['tokens_in'] == 1200 and baseline['tokens_out'] == 80,
    baseline,
)

reply_kind['answer'] = 'bad'
evaluate(after)
check(
    'compare: a task whose coverage dropped is WORSE (exit 1)',
    qe.main(['compare', str(before), str(after)]) == 1,
)
check(
    'compare: an unchanged run passes (exit 0)',
    qe.main(['compare', str(before), str(before)]) == 0,
)
side_by_side = after.with_suffix('.compare.txt')
check(
    'compare: answers side by side for reading',
    side_by_side.is_file() and 'Mình chưa rõ.' in side_by_side.read_text(encoding='utf-8'),
)
server.shutdown()

# ───────────────────────── 3. token_bench loop scenarios ─────────────────────────
bench = load_tool('token_bench')
scenarios = {row['scenario']: row for row in bench._run_loop_scenarios()}
reread, changed, plugin_json = (
    scenarios['reread'],
    scenarios['changed_data'],
    scenarios['plugin_json'],
)
check(
    'bench: re-reading a document saves characters',
    reread['saved_pct'] > 10 and reread['references'] == 1,
    reread,
)
check('bench: changed data hands out no reference', changed['references'] == 0, changed)
check('bench: indented plugin JSON gets compact', plugin_json['saved_pct'] > 10, plugin_json)

# ───────────────────────── 4. section_ab_eval grading ─────────────────────────
ab = load_tool('section_ab_eval')


def case(case_id):
    return next(c for c in ab.CASES if c['id'] == case_id)


loop_case = case('loop')
for style, answer in (
    ('yaml', 'naota_schedule op: create\nmode: full\nenabled: false'),
    ('json', 'naota_schedule({"op": "create", "mode": "full", "enabled": false})'),
    ('kwargs', 'naota_schedule(op = "create", mode = "full", enabled = false)'),
):
    graded = ab.grade(answer, loop_case)
    check(f'ab grade: a {style} tool call covers the loop facts', graded['coverage'] == 1.0, graded)
agent_case = case('agent')
right_folder = 'File `agents/x.md` (not `Naota/agents/`)\ntype: agent\nslug: x\nrole: r\ntags: [a]'
check(
    'ab grade: warning against the old folder is not a fault',
    ab.grade(right_folder, agent_case)['violations'] == [],
)
old_folder = right_folder.replace('`agents/x.md`', '`Naota/agents/x.md`')
check(
    'ab grade: writing into the old folder is', ab.grade(old_folder, agent_case)['violations'] != []
)
roleless = "workflows/w.md\ntype: workflow\nstatus: 'off'\nsteps:\nagents/a.md description: x"
check(
    'ab grade: a workflow whose new agents lack role: is not full',
    ab.grade(roleless, case('workflow'))['missing'] == ['role:'],
)
check(
    'ab grade: a banned dash is a fault',
    ab.grade(f'x {DASH} y', ab.CASES[0])['violations'] == [DASH],
)

print()
if fails:
    print(f'{len(fails)} FAIL')
    raise SystemExit(1)
print('all ok')
