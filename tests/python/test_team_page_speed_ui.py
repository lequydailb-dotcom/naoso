"""Speed of the Teams page: one registry query per list, loading notes, and the opening tab.

    python tests/run.py team_page_speed_ui      (no network)

The owner noticed the Partners and Teams pages were slow to open and blank while they loaded.
With 15 teams the list route opened its own SQLite connection for each member of each team, 225
in total, only to read the registry, and that was about 80% of the time. Reading them in one
batch cut GET /teams from roughly 85 ms to 33 ms. Opening a team was measured too: it costs the
same at 1,500 or 15,000 messages, since those reads are paged and use an index."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import tempfile
from pathlib import Path

LOADING_KEYS = ('ws.loading_list', 'ws.loading_chat', 'teams.loading_list', 'teams.loading_chat')


def section(text, start, end):
    """What follows the first `start` in `text`, up to the next `end`."""
    return text.split(start, 1)[1].split(end, 1)[0]


def dashboard_file(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


def test_batched_registry_lookup_uses_a_single_connection(monkeypatch):
    import resonance_store as RS

    goals = RS.GoalStore(Path(tempfile.mkdtemp()) / 'r.sqlite3')
    as_owner = RS.Principal('owner', 'owner', '/brain')
    keys = [goals.agent_register(as_owner, slug)['agent_key'] for slug in ('lan', 'minh', 'hoa')]

    conn_calls = []
    real_conn = goals._conn

    def counting_conn():
        conn_calls.append(1)
        return real_conn()

    monkeypatch.setattr(goals, '_conn', counting_conn)
    by_key = goals.agents_by_keys('/brain', keys + ['ag_missing', ''])
    assert set(by_key) == set(keys) and len(conn_calls) == 1
    assert by_key[keys[0]]['slug'] == 'lan'
    # Agent keys are scoped to their brain, so another brain sees none of them.
    assert goals.agents_by_keys('/other-brain', keys) == {}
    # Nothing to look up means no connection at all.
    assert goals.agents_by_keys('/brain', []) == {} and len(conn_calls) == 2


def test_team_routes_share_one_registry_read():
    source = (SERVER / 'team_api.py').read_text(encoding='utf-8')
    listing = section(source, "@app.get('/teams')", '@app.')
    assert listing.count('_regs_of(') == 1 and 'api.faces(row, meta, own_members, regs)' in listing
    views = section(source, 'def member_views(', '\n    def ')
    assert 'rs.agent_by_key(' not in views and '_regs_of(rs, root, members)' in views
    assert 'rs.agent_by_key(' not in section(source, 'def authors(', '\n    def ')


def test_loading_notes_and_default_tab():
    workspace = dashboard_file('workspace.js')
    assert 'id="wsList">${loadingHtml(\'ws.loading_list\')}' in workspace
    # From 2026-11-13 the same branch also drops the cached list HTML that lets an identical
    # redraw be skipped.
    first_load_branch = (
        'if (!listLoaded && !list.length) {\n\t\t\thideTip();\n\t\t\tbox.__wsHtml = null;\n'
        "\t\t\tbox.innerHTML = loadingHtml('ws.loading_list');\n\t\t\treturn;\n\t\t}"
    )
    assert first_load_branch in workspace

    teams = dashboard_file('teams.js')
    assert (
        "loadingMarkup('teams.loading_list')" in teams
        and "loadingMarkup('teams.loading_chat')" in teams
    )
    assert 'state.msgsFor !== state.activeId' in teams
    # The owner's rule from 17/11/2026: open on Jobs when the team has jobs, otherwise on Info
    # (defaultTab in teams.js decides).
    select_team = section(teams, 'function selectTeam(', '\n\tfunction ')
    assert (
        'state.side = sideOpenByDefault();' in select_team
        and 'if (state.side) state.tab = defaultTab(null, listedSet && listedSet.counts);'
        in select_team
    )
    assert 'storeSideState(false)' in section(teams, 'function hideSidePanel(', '\n\t}')

    styles = dashboard_file('console.css')
    assert '.pg-loading {' in styles and '.ws-btn.tm-icon { width: 36px; height: 36px;' in styles

    for lang in ('vi', 'en'):
        translations = json.loads(dashboard_file(f'i18n/{lang}.json'))
        for key in LOADING_KEYS:
            assert translations.get(key), (lang, key)


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
