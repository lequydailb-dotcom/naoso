"""Teams page speed: one registry query for the whole list, "Loading" notes, Info tab first.

    python tests/run.py team_page_speed_ui      (no network)

The owner saw the Partners and Teams pages open slowly and stay blank meanwhile. Measured with 15
teams: listing them opened a separate SQLite connection for every member of every team (225 in
all) just to read the registry, which was 80% of the time. A single batched query brought
GET /teams from about 85 ms to about 33 ms. Also measured: opening a team costs the same with
1,500 or 15,000 messages, because those reads are paged and indexed."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import tempfile
from pathlib import Path


def between(text, start, end):
    """The part of `text` after the first `start` and before the next `end`."""
    return text.split(start, 1)[1].split(end, 1)[0]


def read_dashboard(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


def test_agents_by_keys_reads_many_rows_in_one_connection(monkeypatch):
    import resonance_store as RS

    store = RS.GoalStore(Path(tempfile.mkdtemp()) / 'r.sqlite3')
    owner = RS.Principal('owner', 'owner', '/brain')
    agent_keys = [store.agent_register(owner, slug)['agent_key'] for slug in ('lan', 'minh', 'hoa')]

    connections_opened = []
    open_connection = store._conn

    def counted_connection():
        connections_opened.append(1)
        return open_connection()

    monkeypatch.setattr(store, '_conn', counted_connection)
    found = store.agents_by_keys('/brain', agent_keys + ['ag_missing', ''])
    assert set(found) == set(agent_keys) and len(connections_opened) == 1
    assert found[agent_keys[0]]['slug'] == 'lan'
    # Keys belong to one brain; asking from another brain finds nothing.
    assert store.agents_by_keys('/other-brain', agent_keys) == {}
    # An empty key list must not even open a connection.
    assert store.agents_by_keys('/brain', []) == {} and len(connections_opened) == 2


def test_team_list_reads_the_registry_once_for_every_team():
    team_api = (SERVER / 'team_api.py').read_text(encoding='utf-8')
    list_route = between(team_api, "@app.get('/teams')", '@app.')
    assert (
        list_route.count('_regs_of(') == 1
        and 'api.faces(row, meta, own_members, regs)' in list_route
    )
    member_views = between(team_api, 'def member_views(', '\n    def ')
    assert 'rs.agent_by_key(' not in member_views and '_regs_of(rs, root, members)' in member_views
    authors = between(team_api, 'def authors(', '\n    def ')
    assert 'rs.agent_by_key(' not in authors


def test_pages_say_loading_and_teams_open_on_the_info_tab():
    workspace_js = read_dashboard('workspace.js')
    assert 'id="wsList">${loadingHtml(\'ws.loading_list\')}' in workspace_js
    # Since 2026-11-13 this line also clears the cached list HTML used to skip identical redraws.
    empty_list_line = (
        "if (!listLoaded && !list.length) {\n\t\t\thideTip();\n\t\t\tbox.__wsHtml = null;\n"
        "\t\t\tbox.innerHTML = loadingHtml('ws.loading_list');\n\t\t\treturn;\n\t\t}"
    )
    assert empty_list_line in workspace_js

    teams_js = read_dashboard('teams.js')
    assert (
        "loadingMarkup('teams.loading_list')" in teams_js
        and "loadingMarkup('teams.loading_chat')" in teams_js
    )
    assert 'state.msgsFor !== state.activeId' in teams_js
    # Owner, 17/11/2026: a team that has jobs opens on Jobs, one with none opens on Info
    # (see defaultTab in teams.js).
    open_team = between(teams_js, 'function selectTeam(', '\n\tfunction ')
    assert (
        'state.side = sideOpenByDefault();' in open_team
        and 'if (state.side) state.tab = defaultTab(null, listedSet && listedSet.counts);' in open_team
    )
    assert 'storeSideState(false)' in between(teams_js, 'function hideSidePanel(', '\n\t}')

    css = read_dashboard('console.css')
    assert '.pg-loading {' in css and '.ws-btn.tm-icon { width: 36px; height: 36px;' in css

    needed_keys = ('ws.loading_list', 'ws.loading_chat', 'teams.loading_list', 'teams.loading_chat')
    for lang in ('vi', 'en'):
        strings = json.loads(read_dashboard(f'i18n/{lang}.json'))
        for key in needed_keys:
            assert strings.get(key), (lang, key)


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
