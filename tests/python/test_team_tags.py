"""Team tags for grouping projects, and the Teams page reopening the team the owner used last.

Run with `python tests/python/test_team_tags.py`.

The owner asked for two things: entering Teams should open the chat they were working in most
recently, and a team should carry category tags so several teams of one project share a tag. This
drives the real host; no model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-tags-')
BRAIN_DIR = Path(tempfile.mkdtemp(prefix='naota-team-tags-brain-')).resolve()
(BRAIN_DIR / 'agents').mkdir()
for slug, display in (('lan', 'Lan'), ('minh', 'Minh')):
    (BRAIN_DIR / 'agents' / f'{slug}.md').write_text(
        f'---\nname: {display}\nrole: Thành viên\n---\nBạn là {display}.\n',
        encoding='utf-8',
        newline='\n',
    )

import main  # noqa: E402
import team_store  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []
BRAIN = {'brain': str(BRAIN_DIR)}
SAME_ORIGIN = {'origin': 'http://127.0.0.1:8080'}


def check(name, cond, extra=''):
    shown = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


api = main._TEAM_API
# Close any coroutine handed to spawn so no background reply actually runs.
api.deps.spawn = lambda coro: coro.close() if hasattr(coro, 'close') else None
client = TestClient(main.app, base_url='http://127.0.0.1:8080')


def create_team(name):
    body = {'name': name, 'members': ['lan', 'minh'], 'leader_slug': 'lan'}
    return client.post('/teams', params=BRAIN, headers=SAME_ORIGIN, json=body).json()['team']


def set_tags(team, tags):
    return client.patch(
        f"/teams/{team['team_id']}", params=BRAIN, headers=SAME_ORIGIN, json={'tags': tags}
    )


def listed_teams():
    return client.get('/teams', params=BRAIN).json()['teams']


def stored(team):
    return api.teams().get(team['team_id'])


# ---- cleaning ----
clean = team_store.clean_tags
messy = ['  Web  bán hàng ', 'web bán HÀNG', '', 'Q4']
check(
    'tags are trimmed, inner spaces collapsed, empties and case duplicates dropped (first spelling kept)',
    clean(messy) == ['Web bán hàng', 'Q4'],
    clean(messy),
)
check('a comma separated string is accepted', clean('A, B ,a') == ['A', 'B'])
check(
    'at most TAGS_MAX tags of at most TAG_CHARS characters',
    len(clean([f't{i}' for i in range(20)])) == team_store.TAGS_MAX
    and len(clean(['x' * 80])[0]) == team_store.TAG_CHARS,
)
try:
    clean(42)
    refused = False
except team_store.TeamError:
    refused = True
check('a non-list is refused', refused)

web_content, web_ads, game = (
    create_team('Nội dung Web'),
    create_team('Quảng cáo Web'),
    create_team('Game'),
)
check(
    'a new team has no tags and no owner time',
    web_content.get('tags') == [] and web_content.get('owner_at') is None,
    web_content,
)

# ---- PATCH tags ----
for team in (web_content, web_ads):
    tagged = set_tags(team, ['Web bán hàng', ' web bán hàng '])
check(
    'PATCH stores cleaned tags and returns them',
    tagged.status_code == 200 and tagged.json()['team']['tags'] == ['Web bán hàng'],
    tagged.text,
)
from_string = set_tags(web_content, 'nope')
check(
    'PATCH with a plain string still cleans it into a list',
    from_string.status_code == 200 and from_string.json()['team']['tags'] == ['nope'],
    from_string.text,
)
set_tags(web_content, ['Web bán hàng', 'Q4'])
tags_by_team = {t['team_id']: t['tags'] for t in listed_teams()}
check(
    "GET /teams carries every team's tags; two teams share one tag",
    tags_by_team[web_content['team_id']] == ['Web bán hàng', 'Q4']
    and tags_by_team[web_ads['team_id']] == ['Web bán hàng']
    and tags_by_team[game['team_id']] == [],
    tags_by_team,
)
edits = [e for e in api.teams().events(web_content['team_id'], 50) if e['kind'] == 'updated']
check(
    'changing tags is logged like any team edit (before and after)',
    any(
        e['after'].get('tags') == ['Web bán hàng', 'Q4'] and e['before'].get('tags') == ['nope']
        for e in edits
    ),
    edits,
)
check('an empty list removes every tag', set_tags(web_content, []).json()['team']['tags'] == [])

# ---- the team worked in last ----
order_before = [t['team_id'] for t in listed_teams()]
updated_before = stored(game)['updated_at']
opened = client.post(f"/teams/{game['team_id']}/opened", params=BRAIN, headers=SAME_ORIGIN)
game_now = stored(game)
check(
    "POST /opened marks the owner's time on that team",
    opened.status_code == 200 and game_now['owner_at'],
    opened.text,
)
check(
    'opening is not an edit: list order and updated_at stay',
    game_now['updated_at'] == updated_before
    and [t['team_id'] for t in listed_teams()] == order_before,
)
unknown = client.post('/teams/tm_nope/opened', params=BRAIN, headers=SAME_ORIGIN)
check('opening an unknown team is a 404', unknown.status_code == 404)
# A short pause so the message's timestamp is strictly later than the open above.
time.sleep(0.02)
client.post(
    f"/teams/{web_ads['team_id']}/messages",
    params=BRAIN,
    headers=SAME_ORIGIN,
    json={'text': 'Chào cả nhóm', 'client_msg_id': 'm1'},
)
ads_time, game_time = stored(web_ads)['owner_at'], stored(game)['owner_at']
check(
    "sending a message also marks the owner's time, newer than the earlier open",
    ads_time and game_time and ads_time > game_time,
    (ads_time, game_time),
)
teams_now = listed_teams()
latest = max(teams_now, key=lambda t: t.get('owner_at') or 0)
check(
    'GET /teams tells the page which team was worked in last',
    latest['team_id'] == web_ads['team_id'],
    [(t['name'], t['owner_at']) for t in teams_now],
)

page_script = (ROOT / 'dashboard' / 'teams.js').read_text(encoding='utf-8')
check(
    'the page opens the last worked team once per visit and tells the server when a team is opened',
    all(
        needle in page_script
        for needle in ('lastWorkedTeam(state.teams)', 'state.autoOpened = true', "'/opened'")
    ),
)

print()
print(('FAIL - ' + str(len(fails)) + ' check(s)') if fails else 'PASS - test_team_tags')
raise SystemExit(1 if fails else 0)
