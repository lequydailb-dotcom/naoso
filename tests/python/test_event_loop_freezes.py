"""Event loop stalls that GET /health/loop caught on the owner's VPS, one fix pinned per stall.

Run without network: `python tests/run.py event_loop_freezes`.

Ranked by time lost in a 15 minute window, the report listed:
- `packs.signature` called from `mcp_catalog.load` (53 s);
- the Resonance store waiting for a lock under /resonance/agents (26 s);
- a bot's document search walking the entire brain (6 to 7 s per customer question);
- auto learning and reminders building system prompts on the loop itself (2 to 5 s).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import os
from pathlib import Path

import chatbot_grounding as G
import mcp_catalog
import packs

# Every kind of path the document search has to sort out: plain notes, skipped folders, the
# per-group private area, hidden folders, nested names that only look like skipped ones.
SAMPLE_TREE = (
    'a.md',
    'B.txt',
    'x.pdf',
    'CLAUDE.md',
    'agents/a.md',
    'sub/agents/ok.md',
    'workflows/w.md',
    'Memory/m.md',
    '.git/x.md',
    'sub/.hidden/y.md',
    'rieng-theo-nhom/123/k.md',
    'rieng-theo-nhom/123/attachments/k2.md',
    'rieng-theo-nhom/.d/z.md',
    'rieng-theo-nhom/top.md',
    'sub/rieng-theo-nhom/q.md',
    'Attachments/p.md',
    'deep/a/b/c.markdown',
    '05 - Data Cache/d.md',
    'Inbox/i.md',
    'n/node_modules/z.md',
    'sub/readme.md',
    'sub/b.md',
    'sub/b/c.md',
    'shared.md',
    'private-note.md',
)


def _section(source, start, *stops):
    """The text of `source` after `start`, cut at the first of `stops` that follows."""
    body = source.split(start, 1)[1]
    for stop in stops:
        body = body.split(stop, 1)[0]
    return body


def _read_server(name):
    return (SERVER / name).read_text(encoding='utf-8')


def _skipped(folders, name):
    """Outside the private area: is this file dropped by one of the skip lists?"""
    if any(part.lower() in G.BO_QUA or part.startswith('.') for part in folders):
        return True
    if folders and folders[0].lower() in G.BO_QUA_GOC:
        return True
    return name.lower() in G.BO_QUA_FILE


def _reference_walk(root: Path):
    """What the search used to do: rglob every path, then filter. The yardstick for the new walk."""
    for path in sorted(root.rglob('*')):
        if path.suffix.lower() not in G.DUOI or not path.is_file():
            continue
        folders = path.relative_to(root).parts[:-1]
        in_private_area = bool(folders) and folders[0].lower() == G.SCOPED_DIR
        if in_private_area:
            if any(part.startswith('.') for part in folders):
                continue
            scope = G.file_scope(path)
            if scope is None:
                scope = (folders[1],) if len(folders) > 1 else ()
            yield path, scope
        elif not _skipped(folders, path.name):
            yield path, G.file_scope(path)


# ---- document search for bots: only walk folders that can hold a document ----


def test_new_walk_yields_the_same_documents_as_the_full_rglob(tmp_path):
    for rel in SAMPLE_TREE:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('---\ntype: x\n---\nhello\n', encoding='utf-8')
    (tmp_path / 'private-note.md').write_text(
        '---\nchat_scope: 42\n---\nsecret\n', encoding='utf-8'
    )
    assert list(G._ung_vien(tmp_path)) == list(_reference_walk(tmp_path))


def test_new_walk_does_not_descend_into_skipped_folders(tmp_path, monkeypatch):
    for folder in ('.git/objects', 'attachments/2026', 'memory/facts', 'agents'):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / 'n.md').write_text('x', encoding='utf-8')
    (tmp_path / 'doc.md').write_text('x', encoding='utf-8')
    visited = []
    original_walk = os.walk

    def recording_walk(top, *args, **kwargs):
        for here, subdirs, names in original_walk(top, *args, **kwargs):
            visited.append(Path(here).relative_to(tmp_path).as_posix())
            yield here, subdirs, names

    monkeypatch.setattr(G.os, 'walk', recording_walk)
    assert [path.name for path, _scope in G._ung_vien(tmp_path)] == ['doc.md']
    assert visited == ['.']


def test_document_tools_hand_their_work_to_a_thread():
    tools_source = _read_server('chatbot_doc_tools.py')
    for helper in ('_list_sync', '_search_sync', '_read_sync'):
        assert f'await asyncio.to_thread({helper}' in tools_source, helper


# ---- MCP catalog and pack signature: a recent check is trusted ----


def test_catalog_checks_once_until_invalidated_or_the_window_closes(monkeypatch):
    hits = []
    original_signature = packs.signature

    def counting_signature():
        hits.append(1)
        return original_signature()

    monkeypatch.setattr(mcp_catalog, '_packs_signature', counting_signature)
    mcp_catalog.invalidate()
    catalog = mcp_catalog.load()
    for _ in range(50):
        assert mcp_catalog.load() is catalog
    assert len(hits) == 1
    mcp_catalog.invalidate()
    mcp_catalog.load()
    assert len(hits) == 2
    monkeypatch.setattr(mcp_catalog, 'CHECK_S', 0.0)
    mcp_catalog.load()
    assert len(hits) == 3


def test_signature_memo_lasts_until_invalidate(monkeypatch):
    computed = []

    def next_signature():
        computed.append(1)
        return ('sig', len(computed))

    monkeypatch.setattr(packs, '_signature_now', next_signature)
    packs.invalidate()
    remembered = packs.signature()
    assert packs.signature() == remembered and len(computed) == 1
    # pack_install calls this after every install, removal or consent change.
    packs.invalidate()
    assert packs.signature() != remembered
    # The kill switch is looked up on each call, the memo never hides it.
    monkeypatch.setenv('NAOTA_DISABLE_PACKS', '1')
    assert packs.signature() == 'off'


def test_pack_changes_and_core_off_drop_the_catalog():
    pack_invalidate = _section(_read_server('packs.py'), 'def invalidate():', '\ndef ')
    assert 'mcp_catalog.invalidate()' in pack_invalidate
    assert 'mcp_catalog.invalidate()' in _section(_read_server('core_off.py'), 'def dat(')


# ---- Resonance store: one connection object per file, WAL set only once ----


def test_store_is_shared_per_file_and_rebuilt_after_the_file_goes(tmp_path, monkeypatch):
    import resonance_store as RS

    constructed = []
    original_init = RS.GoalStore.__init__

    def recording_init(self, path=None):
        constructed.append(path)
        original_init(self, path)

    monkeypatch.setattr(RS.GoalStore, '__init__', recording_init)
    db = tmp_path / 'resonance.sqlite3'
    first = RS.shared(db)
    assert RS.shared(db) is first and RS.shared(db) is first and len(constructed) == 1
    for leftover in tmp_path.iterdir():
        leftover.unlink()
    second = RS.shared(db)
    assert second is not first and len(constructed) == 2
    RS._SHARED.pop(str(db), None)


def test_wal_is_requested_only_while_the_file_is_not_wal_yet(tmp_path):
    import resonance_store as RS

    store = RS.GoalStore(tmp_path / 'r.sqlite3')
    with contextlib.closing(store._conn()) as conn:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
    conn_body = _section(
        _read_server('resonance_store.py'), 'def _conn(self)', '\n    def ', '\n    class '
    )
    # Reading the current mode comes first; the WAL pragma sits inside the "not WAL yet" branch.
    split_at = conn_body.index("if str(mode).lower() != 'wal':")
    assert "PRAGMA journal_mode').fetchone()[0]" in conn_body[:split_at]
    assert 'PRAGMA journal_mode=WAL' in conn_body[split_at:]


def test_goal_plugin_goes_through_the_shared_store():
    plugin = ROOT / 'system' / 'plugins' / 'naota-goal' / 'plugin.py'
    plugin_source = plugin.read_text(encoding='utf-8')
    assert 'RS.GoalStore()' not in plugin_source and plugin_source.count('RS.shared()') == 3


# ---- prompts for background work are built off the loop ----


def test_background_jobs_build_prompts_in_a_thread():
    on_thread = 'await asyncio.to_thread(self.deps.build_system_prompt, brain)'
    learn_source = _read_server('learn.py')
    assert on_thread in learn_source
    assert 'system_prompt=self.deps.build_system_prompt(' not in learn_source
    reminders_source = _read_server('reminders.py')
    assert on_thread in reminders_source
    assert 'await asyncio.to_thread(self.deps.build_agent_prompt, brain, agent)' in reminders_source
    loops_source = _read_server('self_improve.py')
    assert on_thread in loops_source
    loop_agent_call = "await asyncio.to_thread(self.deps.build_agent_prompt, brain, loop['agent'])"
    assert loop_agent_call in loops_source


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
