"""T4: the VPS measurement script `tools/team_adaptive_vps_measure.py` follows the right path when
pointed at a FAKE HTTP server on 127.0.0.1.

Run with `python tests/run.py team_t4_vps_script -v`.

It never touches a VPS: the fake server is an `http.server` inside the test process that answers in
the same shape as the real routes (`/teams` carries `session_id`, `faces` and `counts`, but no
message count). Checked: the team with the MOST messages is picked (counted read-only from
`conversations.db`, or estimated from the message page when there is no store), `GET
/agents/{slug}/pulse` is measured with the slug of `faces[0]`, only GET requests are sent, and
nothing is written to the store.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import hashlib
import importlib.util
import io
import json
import sqlite3
import tempfile
import threading
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

fails = []


def check(name, cond, extra=''):
    shown = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


def load_measure_script():
    path = Path(ROOT) / 'tools' / 'team_adaptive_vps_measure.py'
    spec = importlib.util.spec_from_file_location('vps_measure', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VM = load_measure_script()


def face(slug, display):
    return {'slug': slug, 'name': display, 'avatar': ''}


# What /teams returns. The small team comes first on purpose, so "first in the list" is wrong.
TEAMS = [
    {
        'team_id': 'tm_small',
        'session_id': 's_small',
        'name': 'Nhỏ',
        'counts': {'running': 0, 'waiting': 0, 'blocked': 0},
        'faces': [face('nho', 'Nhỏ')],
        'member_count': 1,
    },
    {
        'team_id': 'tm_big',
        'session_id': 's_big',
        'name': 'Lớn',
        'counts': {'running': 1, 'waiting': 0, 'blocked': 0},
        'faces': [face('lan', 'Lan'), face('minh', 'Minh')],
        'member_count': 2,
    },
]
# Messages on the first page of each team, used when the script has no store to count from.
FIRST_PAGE_SIZE = {'tm_small': 3, 'tm_big': 40}
requests_seen = []


class FakeHost(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, payload, status=200):
        body = json.dumps(payload).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Server-Timing', 'app;dur=1.5')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self, path):
        if path == '/health':
            return {'ok': True}
        if path == '/teams':
            return {'ok': True, 'teams': TEAMS}
        parts = path.strip('/').split('/')
        if parts[0] == 'teams' and len(parts) == 2:
            return {'ok': True, 'team': next(t for t in TEAMS if t['team_id'] == parts[1])}
        if parts[0] == 'teams' and len(parts) == 3 and parts[2] == 'messages':
            page = [{'id': i} for i in range(FIRST_PAGE_SIZE[parts[1]])]
            return {'ok': True, 'messages': page, 'has_more': False}
        if parts[0] == 'agents' and len(parts) == 3 and parts[2] == 'pulse':
            return {'ok': True, 'slug': parts[1]}
        return None

    def do_GET(self):  # noqa: N802
        path = self.path.split('?')[0]
        requests_seen.append(('GET', path))
        payload = self._route(path)
        if payload is None:
            return self._reply({'ok': False}, 404)
        return self._reply(payload)

    def do_POST(self):  # noqa: N802
        requests_seen.append(('POST', self.path))
        self._reply({'ok': False}, 405)


server = ThreadingHTTPServer(('127.0.0.1', 0), FakeHost)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f'http://127.0.0.1:{server.server_address[1]}'

# A read-only chat store: 50 messages in the small team's session, 900 in the big one's.
state_dir = Path(tempfile.mkdtemp(prefix='t4-vps-stub-'))
chat_db = state_dir / 'conversations.db'
with sqlite3.connect(chat_db) as conn:
    conn.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY)')
    conn.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, content TEXT)')
    conn.execute('CREATE TABLE dm_reactions(session_id TEXT)')
    conn.executemany(
        'INSERT INTO messages(session_id, content) VALUES(?, ?)',
        [('s_small', 'x')] * 50 + [('s_big', 'y')] * 900,
    )


def fingerprint():
    return hashlib.sha256(chat_db.read_bytes()).hexdigest()


store_hash = fingerprint()


def measure(*extra_args):
    """Run the script's main() in-process; return its exit code and parsed JSON report."""
    args = ['--owner-approved', 'test-stub', '--base-url', BASE, *extra_args]
    captured = io.StringIO()
    with redirect_stdout(captured):
        code = VM.main(args)
    printed = captured.getvalue()
    return code, (json.loads(printed) if code == 0 and printed.strip() else {})


code, report = measure('--state-dir', str(state_dir), '--runs', '2', '--readers', '1')
check('chạy được trên máy chủ giả ở 127.0.0.1 (mã 0)', code == 0, code)
chosen = report.get('measured_team', {})
routes = report.get('routes', {})
check(
    'chọn nhóm nhiều tin nhất theo kho chỉ đọc (900 tin, không phải nhóm đầu danh sách)',
    chosen.get('team_id') == 'tm_big'
    and chosen.get('messages') == 900
    and 'chỉ đọc' in chosen.get('how', ''),
    chosen,
)
check('slug lấy từ faces[0] của nhóm đó', chosen.get('pulse_slug') == 'lan', chosen)
check(
    'đo cả GET /agents/{slug}/pulse',
    'GET /agents/{slug}/pulse' in routes and ('GET', '/agents/lan/pulse') in requests_seen,
    list(routes),
)
check(
    'đo trang nhóm và trang tin của đúng nhóm đó',
    ('GET', '/teams/tm_big') in requests_seen
    and ('GET', '/teams/tm_big/messages') in requests_seen
    and ('GET', '/teams/tm_small') not in requests_seen,
)
check(
    'có Server-Timing trong kết quả',
    routes.get('GET /teams', {}).get('server_timing_p50_ms') == 1.5,
)
check(
    'chỉ gửi GET, không POST nào',
    requests_seen and all(method == 'GET' for method, _ in requests_seen),
    requests_seen[-5:],
)
check(
    'không ghi gì vào kho (nội dung conversations.db y nguyên, không sinh WAL)',
    fingerprint() == store_hash and not (state_dir / 'conversations.db-wal').exists(),
)
check(
    'đếm dòng các kho chỉ đọc có mặt trong kết quả',
    report.get('stores', {}).get('conversations.db', {}).get('messages') == 950,
    report.get('stores'),
)

# Without a store the script falls back to the message pages fetched over GET.
requests_seen.clear()
code, report = measure('--runs', '1', '--readers', '1')
chosen = report.get('measured_team', {})
check(
    'không có kho: chọn theo trang tin qua GET (gần đúng), vẫn đúng nhóm lớn và đo pulse',
    code == 0
    and chosen.get('team_id') == 'tm_big'
    and 'gần đúng' in chosen.get('how', '')
    and chosen.get('pulse_slug') == 'lan',
    chosen,
)
check(
    'hàm thuần: không faces thì không đo pulse',
    VM.first_slug({'faces': []}) == '' and VM.first_slug({'members': [{'slug': 'x'}]}) == '',
)
server.shutdown()

print(f'\n{len(fails)} FAIL' if fails else '\nOK')
raise SystemExit(1 if fails else 0)
