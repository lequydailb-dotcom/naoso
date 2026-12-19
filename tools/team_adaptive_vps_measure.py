"""CHƯA CHẠY. Bộ đo nhóm chat thích nghi ngay TRÊN VPS (T4). Chỉ ĐỌC, viết sẵn để dùng khi chủ dự án cho phép.

TRẠNG THÁI: chưa chạy lần nào. Chưa có lệnh duyệt trực tiếp của chủ dự án thì không ai được chạy (GOAL mục 10, 13).
Script KHÔNG tự nối tới VPS nào. Người vận hành vào VPS theo cách quen thuộc, chép script vào trong container Naota
rồi chạy ở ĐÓ, nhắm vào chính Naota trong container (mặc định http://127.0.0.1:8080).

    python team_adaptive_vps_measure.py --owner-approved "<mã duyệt hay link tin duyệt>" \\
        --base-url http://127.0.0.1:8080 --state-dir /app/state --brain "<tên brain>" --out vps-t4.json

Những gì script làm, tất cả chỉ đọc:
- HTTP: chỉ GET (danh sách nhóm, trang nhóm, trang tin, khung nhịp của trợ lý, /health). Không POST, không thả
  reaction, không gửi tin, không bật tắt gì, không gọi model. Phiên đăng nhập lấy từ biến môi trường
  NAOTA_MEASURE_COOKIE (chuỗi Cookie của trình duyệt đã đăng nhập) và không bị ghi vào file kết quả.
- SQLite: mở bằng `mode=ro` (URI chỉ đọc), chỉ đếm dòng và đo cỡ file; không ghi, không VACUUM, không tạo chỉ mục.
- Header `Server-Timing` (app;dur=) cho biết riêng phần thời gian Naota xử lý, tách khỏi phần đi qua proxy.

Kết quả là một JSON: máy, phiên bản, số dòng từng kho, p50/p95 của từng route (thời gian vòng và Server-Timing),
và độ trễ `/health` khi có tải đọc song song (dấu hiệu event loop bị giữ). Đem so với team-chat-t4-bench (máy
local, engine giả).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sqlite3
import statistics
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

# Mỗi kho SQLite trong thư mục state và các bảng cần đếm dòng.
STORES = {
    'team.sqlite3': ('teams', 'team_members', 'team_reactions', 'team_turns', 'team_replies'),
    'conversations.db': ('sessions', 'messages', 'dm_reactions'),
    'resonance.sqlite3': (
        'resonance_agents',
        'agent_calls',
        'agent_pulse',
        'pulse_signals',
        'pulse_contrib',
    ),
    'agent_judge.sqlite3': ('decisions',),
    'kanban.sqlite3': ('tasks',),
}
LOCAL_HOSTS = ('127.0.0.1', 'localhost', '::1')
TIMING_PREFIX = 'app;dur='
SAMPLE_LIMIT = 30  # số nhóm tối đa phải dò trang tin khi không có kho để đếm


def _server_ms(header: str):
    """Số mili giây Naota tự báo trong Server-Timing, hoặc None khi không đọc được."""
    if not header.startswith(TIMING_PREFIX):
        return None
    first = header[len(TIMING_PREFIX) :].split(',')[0]
    try:
        return float(first)
    except ValueError:
        return None


def fetch(base, path, params, cookie, timeout=30):
    """Một lần GET: trả (mili giây cả vòng, mili giây phía máy chủ hoặc None, thân trả về)."""
    query = '?' + urllib.parse.urlencode(params) if params else ''
    headers = {'Cookie': cookie} if cookie else {}
    req = urllib.request.Request(base.rstrip('/') + path + query, method='GET', headers=headers)
    began = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as answer:
        payload = answer.read()
        timing = answer.headers.get('server-timing', '')
    elapsed = (time.perf_counter() - began) * 1000.0
    return elapsed, _server_ms(timing), payload


def percentile(samples, fraction):
    if not samples:
        return 0.0
    ordered = sorted(samples)
    spot = int(round(fraction * (len(ordered) - 1)))
    return ordered[min(len(ordered) - 1, max(0, spot))]


def _open_readonly(db: Path):
    return sqlite3.connect(f'file:{db.as_posix()}?mode=ro', uri=True, timeout=5)


def count_stores(state: Path) -> dict:
    summary = {}
    for filename, tables in STORES.items():
        db = state / filename
        if not db.is_file():
            summary[filename] = {'present': False}
            continue
        entry = {'present': True, 'bytes': db.stat().st_size}
        conn = _open_readonly(db)
        try:
            for table in tables:
                try:
                    entry[table] = conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                except sqlite3.Error:
                    entry[table] = None
        finally:
            conn.close()
        summary[filename] = entry
    return summary


def count_messages(state: Path, session_ids: list) -> dict:
    """Số tin của mỗi phiên nhóm, đọc `conversations.db` chỉ đọc bằng một câu GROUP BY theo chỉ mục phiên."""
    db = state / 'conversations.db'
    wanted = [str(item) for item in session_ids if item]
    if not db.is_file() or not wanted:
        return {}
    marks = ','.join('?' * len(wanted))
    sql = (
        f'SELECT session_id, COUNT(*) FROM messages WHERE session_id IN ({marks}) '
        'GROUP BY session_id'
    )
    conn = _open_readonly(db)
    try:
        return {str(sid): int(total) for sid, total in conn.execute(sql, wanted)}
    finally:
        conn.close()


def _session_key(team) -> str:
    return str(team.get('session_id') or '')


def largest_by_count(teams: list, counts: dict) -> tuple:
    """(nhóm nhiều tin nhất, cách đếm) khi kho có số đếm; không có thì (None, '') để dò bằng trang tin."""
    if not teams or not counts:
        return None, ''
    top = max(teams, key=lambda team: counts.get(_session_key(team), 0))
    return top, 'conversations.db (chỉ đọc)'


def latest_page_size(base, team, params, cookie) -> int:
    """Ước lượng khi không có kho: số tin của trang 200 tin mới nhất, thêm 1 nếu còn trang cũ hơn."""
    _, _, payload = fetch(
        base, f"/teams/{team['team_id']}/messages", dict(params, limit=200), cookie
    )
    page = json.loads(payload)
    return len(page.get('messages') or []) + (1 if page.get('has_more') else 0)


def first_slug(team: dict) -> str:
    """Slug của gương mặt đứng đầu (trưởng nhóm trước) trong dòng `faces` của danh sách nhóm."""
    for face in team.get('faces') or []:
        if face.get('slug'):
            return str(face['slug'])
    return ''


def _parse(argv):
    parser = argparse.ArgumentParser(
        description='CHƯA CHẠY: đo chỉ đọc trên VPS, cần chủ dự án duyệt'
    )
    parser.add_argument(
        '--owner-approved', default='', help='mã hay link tin duyệt của chủ dự án (bắt buộc)'
    )
    parser.add_argument('--base-url', default='http://127.0.0.1:8080')
    parser.add_argument('--state-dir', default=os.environ.get('NAOTA_STATE_DIR', ''))
    parser.add_argument('--brain', default='brain')
    parser.add_argument('--runs', type=int, default=20)
    parser.add_argument(
        '--readers', type=int, default=4, help='số luồng GET đồng thời khi đo /health có tải'
    )
    parser.add_argument('--out', default='')
    return parser.parse_args(argv)


def _refusal(opts):
    """Lời từ chối khi chưa được phép đo, hoặc None khi đã đủ điều kiện."""
    if not opts.owner_approved.strip():
        return (
            'DỪNG: chưa có duyệt của chủ dự án (--owner-approved). Script này chưa chạy lần nào và chỉ chạy '
            'khi được cho phép.'
        )
    if (urllib.parse.urlparse(opts.base_url).hostname or '') not in LOCAL_HOSTS:
        return 'DỪNG: chỉ đo Naota ngay trong container (127.0.0.1); không đo qua mạng.'
    return None


def _time_route(opts, path, params, cookie):
    rounds, server = [], []
    for _ in range(opts.runs):
        elapsed, own, _ = fetch(opts.base_url, path, params, cookie)
        rounds.append(elapsed)
        if own is not None:
            server.append(own)
    return {
        'round_trip_p50_ms': round(statistics.median(rounds), 1),
        'round_trip_p95_ms': round(percentile(rounds, 0.95), 1),
        'server_timing_p50_ms': round(statistics.median(server), 1) if server else None,
        'server_timing_p95_ms': round(percentile(server, 0.95), 1) if server else None,
    }


def _health_under_load(opts, routes, cookie):
    """Đo /health khi có luồng đọc chạy song song: độ trễ vọt lên nghĩa là event loop bị giữ."""
    halt = threading.Event()
    samples = []

    def keep_reading(path, params):
        while not halt.is_set():
            try:
                fetch(opts.base_url, path, params, cookie)
            except Exception:  # noqa: BLE001
                time.sleep(0.2)

    targets = [route for name, route in routes.items() if name != 'GET /health']
    workers = []
    if targets:
        for index in range(opts.readers):
            path, params = targets[index % len(targets)]
            workers.append(threading.Thread(target=keep_reading, args=(path, params), daemon=True))
    for worker in workers:
        worker.start()
    for _ in range(opts.runs * 2):
        elapsed, _, _ = fetch(opts.base_url, '/health', {}, cookie)
        samples.append(elapsed)
        time.sleep(0.05)
    halt.set()
    return {
        'readers': len(workers),
        'p50_ms': round(statistics.median(samples), 1),
        'p95_ms': round(percentile(samples, 0.95), 1),
        'max_ms': round(max(samples), 1),
    }


def main(argv=None) -> int:
    opts = _parse(argv)
    refusal = _refusal(opts)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    cookie = os.environ.get('NAOTA_MEASURE_COOKIE', '')
    scope = {'brain': opts.brain}
    report = {
        'kind': 't4_vps_readonly',
        'approved_by': opts.owner_approved.strip()[:200],
        'date': time.strftime('%Y-%m-%d %H:%M:%S'),
        'machine': {
            'platform': platform.platform(),
            'python': platform.python_version(),
            'cpu_count': os.cpu_count(),
        },
    }
    if opts.state_dir:
        report['stores'] = count_stores(Path(opts.state_dir))
    _, _, payload = fetch(opts.base_url, '/teams', scope, cookie)
    teams = json.loads(payload).get('teams') or []
    report['teams_seen'] = len(teams)
    counts = {}
    if opts.state_dir:
        counts = count_messages(Path(opts.state_dir), [team.get('session_id') for team in teams])
    chosen, method = largest_by_count(teams, counts)
    if chosen is None and teams:
        sized = [
            (latest_page_size(opts.base_url, team, scope, cookie), team)
            for team in teams[:SAMPLE_LIMIT]
        ]
        chosen = max(sized, key=lambda pair: pair[0])[1]
        method = 'trang 200 tin mới nhất qua GET (gần đúng, tối đa 30 nhóm)'
    routes = {'GET /health': ('/health', {}), 'GET /teams': ('/teams', scope)}
    if chosen:
        team_id = chosen['team_id']
        report['measured_team'] = {
            'team_id': team_id,
            'how': method,
            'messages': counts.get(_session_key(chosen)) if counts else None,
        }
        routes['GET /teams/{id}'] = (f'/teams/{team_id}', scope)
        routes['GET /teams/{id}/messages'] = (f'/teams/{team_id}/messages', scope)
        slug = first_slug(chosen)
        if slug:
            report['measured_team']['pulse_slug'] = slug
            routes['GET /agents/{slug}/pulse'] = (f'/agents/{slug}/pulse', scope)
    report['routes'] = {
        name: _time_route(opts, path, params, cookie) for name, (path, params) in routes.items()
    }
    report['health_under_read_load'] = _health_under_load(opts, routes, cookie)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if opts.out:
        Path(opts.out).write_text(text + '\n', encoding='utf-8', newline='\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
