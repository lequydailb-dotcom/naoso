"""Đo thời gian API của các route nhóm chat team (spec team-chat-design mục 12.5, 17; ca TC38).

    python tools/team_perf_bench.py                  # 50 teams, 5,000 messages, 20 calls per route
    python tools/team_perf_bench.py --teams 50 --messages 5000 --runs 20 --out ket-qua.json

Builds a THROWAWAY state (a fresh folder, real data untouched) with a temporary brain holding two assistants, then
calls the real routes of ``main.app`` through TestClient (in process, no network). It times the SERVER SIDE of each
call and prints the median and p95 together with details of the machine. No model is called and no orchestration
loop runs. Numbers from a local machine are NOT VPS numbers (spec 17): conclusions about a VPS need a separate run
there, approved by the project owner.

Rendering the chat in a browser is measured elsewhere (see team-chat-t4); this script covers the API only.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_ASSISTANTS = (('lan', 'Lan'), ('minh', 'Minh'))
_NOTE = 'Thời gian phía server qua TestClient trong tiến trình; KHÔNG phải số đo VPS, KHÔNG gồm thời gian trình duyệt.'


def _options(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--teams', type=int, default=50)
    parser.add_argument(
        '--messages', type=int, default=5000, help='tổng số tin, chia đều cho các nhóm'
    )
    parser.add_argument('--runs', type=int, default=20)
    parser.add_argument('--out', default='')
    return parser.parse_args(argv)


def _scratch_brain() -> Path:
    """A temporary state folder (set as NAOTA_STATE_DIR) and a brain with two assistants; returns the brain."""
    scratch = Path(tempfile.mkdtemp(prefix='naota-team-bench-'))
    state = scratch / 'state'
    os.environ['NAOTA_STATE_DIR'] = str(state)
    state.mkdir()
    agents = scratch / 'brain' / 'agents'
    agents.mkdir(parents=True)
    for slug, name in _ASSISTANTS:
        card = f'---\nname: {name}\nrole: Thành viên\n---\nBạn là {name}.\n'
        (agents / f'{slug}.md').write_text(card, encoding='utf-8', newline='\n')
    return scratch / 'brain'


def _seed(client, store, query: str, teams: int, per_team: int):
    """Create the teams and fill each with alternating owner and assistant messages; returns (team, session) ids."""
    created = []
    for index in range(teams):
        body = {'name': f'Nhóm {index:02d}', 'members': ['lan', 'minh'], 'leader_slug': 'lan'}
        team = client.post(f'/teams{query}', json=body).json()['team']
        created.append((team['team_id'], team['session_id']))
    for team_id, session_id in created:
        for number in range(per_team):
            from_owner = number % 2 == 0
            store.append_team_message(
                session_id,
                'user' if from_owner else 'assistant',
                f'Tin {number} của nhóm {team_id}: doanh thu, kế hoạch, việc cần làm số {number}',
                author_kind='owner' if from_owner else 'agent',
                author_ref='' if from_owner else 'x',
                client_msg_id=f'b{number}' if from_owner else None,
            )
    return created


def _time_route(client, label: str, url: str, runs: int) -> dict:
    client.get(url)  # warm-up call, not counted
    samples = []
    for _ in range(runs):
        started = time.perf_counter()
        response = client.get(url)
        samples.append((time.perf_counter() - started) * 1000)
        assert response.status_code == 200, (label, response.status_code, response.text[:200])
    samples.sort()
    p95_index = max(0, int(len(samples) * 0.95) - 1)
    return {
        'median_ms': round(statistics.median(samples), 2),
        'p95_ms': round(samples[p95_index], 2),
        'runs': runs,
    }


def _machine() -> dict:
    return {
        'platform': platform.platform(),
        'python': platform.python_version(),
        'processor': platform.processor(),
        'cpu_count': os.cpu_count(),
    }


def main(argv=None) -> int:
    options = _options(argv)
    brain = _scratch_brain()
    sys.path.insert(0, str(ROOT / 'server'))
    import main as M  # noqa: E402
    from fastapi.testclient import TestClient  # noqa: E402

    # no background work: a spawned coroutine is closed instead of run
    M._TEAM_API.deps.spawn = lambda coro: coro.close() if hasattr(coro, 'close') else None
    client = TestClient(M.app, base_url='http://127.0.0.1:8080')
    query = f'?brain={brain}'

    seed_started = time.perf_counter()
    per_team = max(1, options.messages // max(1, options.teams))
    created = _seed(client, M.get_store(), query, options.teams, per_team)
    seed_seconds = time.perf_counter() - seed_started
    team_id, _session = created[len(created) // 2]

    base = f'/teams/{team_id}'
    routes = {
        'GET /teams': f'/teams{query}',
        'GET /teams/{id}': f'{base}{query}',
        'GET /teams/{id}/queue': f'{base}/queue{query}',
        'GET /teams/{id}/messages (trang đầu 30)': f'{base}/messages{query}',
        'GET /teams/{id}/messages (200)': f'{base}/messages{query}&limit=200',
        'GET /teams/{id}/search': f'{base}/search{query}&q=doanh%20thu%20ke%20hoach',
        'GET /teams/{id}/turns': f'{base}/turns{query}',
    }
    timings = {
        label: _time_route(client, label, url, options.runs) for label, url in routes.items()
    }
    first_page = client.get(f'{base}/messages{query}').json()
    report = {
        'kind': 'api_server_side_local',
        'note': _NOTE,
        'machine': _machine(),
        'dataset': {
            'teams': options.teams,
            'messages_total': per_team * options.teams,
            'messages_per_team': per_team,
        },
        'seed_seconds': round(seed_seconds, 2),
        'open_team_loads': {
            'messages': len(first_page['messages']),
            'has_more': first_page['has_more'],
        },
        'routes': timings,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if options.out:
        Path(options.out).write_text(text + '\n', encoding='utf-8', newline='\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
