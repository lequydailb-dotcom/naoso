"""Opening a team no longer totals its model usage (owner, 18/11/2026: the team chat sat on
"Loading the team's messages..." for a long time).

    python tests/run.py team_open_no_usage -v

The chat only draws messages after GET /teams/{id} replies, and that route used to sum every model
call the team had ever made (`quality_usage`), a cost that keeps growing as the team ages, even
though the dashboard stopped showing those numbers on 17/11/2026. What holds now:

1. GET /teams/{id} replies without calling `team_usage.team_usage` and has no `quality_usage`.
2. GET /teams/{id}/usage still returns the numbers, via the shared cache (many readers, one sum).
3. No dashboard script reads `quality_usage` off the team record.

Runs on a fake usage function, a temporary state folder and brain; no network, no model.
"""

from _paths import ROOT, SERVER  # noqa: F401
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-open-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-team-open-brain-'))
agents_dir = BRAIN / 'agents'
agents_dir.mkdir()
for member in ('lan', 'minh'):
    card = f'---\nname: {member}\nrole: Helper\n---\nStay in scope.\n'
    (agents_dir / f'{member}.md').write_text(card, encoding='utf-8', newline='\n')

import main  # noqa: E402
import team_api  # noqa: E402
import team_usage  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed_names = []


def check(name, passed, detail=''):
    note = f'  {str(detail)[:300]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + name + note)
    if not passed:
        failed_names.append(name)


# Keep background work and notifications out of the test.
main._TEAM_API.deps.spawn = lambda coro: coro.close() if hasattr(coro, 'close') else None
main._TEAM_API.deps.notify = lambda *args: None
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
brain_query = f'?brain={BRAIN}'

created = client.post(
    f'/teams{brain_query}',
    json={'name': 'Shop', 'members': ['lan', 'minh'], 'leader_slug': 'lan'},
)
check('a team is created', created.status_code == 200, created.text)
team_id = created.json()['team']['team_id']
team_url = f'/teams/{team_id}{brain_query}'
usage_url = f'/teams/{team_id}/usage{brain_query}'

usage_calls = []


def counting_team_usage(asked_team_id):
    usage_calls.append(asked_team_id)
    return {
        'team_id': asked_team_id,
        'attempts': len(usage_calls),
        'cost_behavior': 'observe_only',
    }


team_api._usage_cache.clear()
team_api._usage_flights.clear()
with patch.object(team_usage, 'team_usage', counting_team_usage):
    opened = client.get(team_url)
    check('GET /teams/{id} answers', opened.status_code == 200, opened.text)
    check('and adds nothing up: the usage function is never called', usage_calls == [], usage_calls)
    payload = opened.json()
    team_record = payload.get('team', {})
    check(
        'and carries no usage block',
        'quality_usage' not in team_record,
        list(team_record)[:40],
    )
    check(
        'the rest of the record is still there (members, queue counts, pinned, typing)',
        payload['team'].get('members')
        and 'counts' in payload['team']
        and 'pinned' in payload
        and 'typing' in payload,
        opened.text[:300],
    )
    for _ in range(3):
        client.get(team_url)
    check('opening it again and again still adds nothing up', usage_calls == [], usage_calls)

    first_read = client.get(usage_url)
    check(
        'GET /teams/{id}/usage gives the figures',
        first_read.status_code == 200 and first_read.json()['usage']['attempts'] == 1,
        first_read.text,
    )
    second_read = client.get(usage_url)
    check(
        "a second read within the cache's time reuses them (added up once)",
        second_read.status_code == 200
        and second_read.json()['usage']['attempts'] == 1
        and usage_calls == [team_id],
        (second_read.text, usage_calls),
    )

team_api_source = (Path(ROOT) / 'server' / 'team_api.py').read_text(encoding='utf-8')
check(
    'source: GET /teams/{id} builds its answer without the usage block',
    'view["quality_usage"]' not in team_api_source
    and "'team': team_view, 'typing': typing, 'pinned': pinned" in team_api_source
    and 'team_view = api.view(team)' in team_api_source
    and 'typing = api.teams().active_turns(team_id)' in team_api_source,
)
all_dashboard_js = ''.join(
    script.read_text(encoding='utf-8') for script in (Path(ROOT) / 'dashboard').glob('*.js')
)
check(
    'dashboard: no page reads quality_usage from the team record',
    'quality_usage' not in all_dashboard_js,
)

print()
if failed_names:
    print(f'{len(failed_names)} FAILED: {failed_names}')
    raise SystemExit(1)
print('ALL OK')
