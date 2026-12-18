"""A bot reads its Agent's documents, never the whole brain.

    python tests/run.py bot_agent_docs      (no network)

Before, a bot's documents were every .md/.txt file of its brain (minus the operating folders), so a
bot running on the owner's main brain could quote any private note to a customer, and every
question walked the whole brain. Now: the files listed in the Documents section of the bot's Agent,
the chat-scoped folder `rieng-theo-nhom/`, and the Google files linked from the Agent (unchanged).
No bot on the turn, no Agent, or an Agent with no file: no shared document."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import re
from pathlib import Path

import chatbot_doc_tools
import chatbot_grounding as grounding
import chatbot_runtime
import turn_context


def _brain(tmp_path: Path) -> Path:
    files = {
        'sources/bang-gia.md': '# Bảng giá\nNước mắm 40 độ giá 120 nghìn một chai.\n',
        'sources/doi-tra.md': '# Đổi trả\nĐổi trả trong 7 ngày.\n',
        '01 - Daily Log/2026-11-09.md': '# Nhật ký\nDoanh thu hôm nay 9 triệu, khách VIP tên Lan.\n',
        'wiki/chien-luoc.md': '---\nchat_scope: 999\n---\n# Chiến lược giá\nGiá vốn chai 40 độ 55 nghìn.\n',
        'memory/facts/x.md': '# Ký ức\nbí mật\n',
        'rieng-theo-nhom/42/hop-dong.md': '# Hợp đồng\nKhách 42 đặt cọc 2 triệu.\n',
        'outside.md': '# Ngoài\nkhông được thấy\n',
    }
    for rel, text in files.items():
        file_path = tmp_path / 'brain' / rel
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(text, encoding='utf-8')
    return tmp_path / 'brain'


PINNED_FILES = (
    'sources/bang-gia.md',
    'sources/doi-tra.md',
    'memory/facts/x.md',
    '../escape.md',
    'wiki/chien-luoc.md',
)


def test_only_the_agent_files_and_the_scoped_folder_are_documents(tmp_path):
    brain_dir = _brain(tmp_path)
    (tmp_path / 'escape.md').write_text('# Thoát\nngoài brain\n', encoding='utf-8')
    # memory/ stays an operating folder even when listed, `..` never leaves the brain, and a pinned
    # `chat_scope` file stays private to its chat.
    shared_docs = grounding.ds_tai_lieu(brain_dir, None, PINNED_FILES)

    assert shared_docs == ['sources/bang-gia.md', 'sources/doi-tra.md']
    assert grounding.ds_tai_lieu(brain_dir, '42', PINNED_FILES) == shared_docs + [
        'rieng-theo-nhom/42/hop-dong.md'
    ]
    assert grounding.ds_tai_lieu(brain_dir, '999', PINNED_FILES) == shared_docs + [
        'wiki/chien-luoc.md'
    ]
    whole_set = grounding.ds_tai_lieu(brain_dir, None)
    assert '01 - Daily Log/2026-11-09.md' in whole_set and 'outside.md' in whole_set


def test_search_never_reaches_a_note_that_is_not_the_agents(tmp_path):
    brain_dir = _brain(tmp_path)
    grounding.xoa_cache()
    assert (
        grounding.thu_thap(brain_dir, 'doanh thu hôm nay khách VIP', files=PINNED_FILES)['co']
        is False
    )
    assert grounding.thu_thap(brain_dir, 'doanh thu hôm nay khách VIP')['co'] is True
    found = grounding.thu_thap(brain_dir, 'giá nước mắm 40 độ một chai', files=PINNED_FILES)
    assert found['co'] and found['nguon'] == ['sources/bang-gia.md']
    assert (
        grounding.thu_thap(brain_dir, 'đặt cọc hợp đồng', chat_id='42', files=PINNED_FILES)['co']
        is True
    )
    assert (
        grounding.thu_thap(brain_dir, 'đặt cọc hợp đồng', chat_id='7', files=PINNED_FILES)['co']
        is False
    )
    assert grounding.ds_tai_lieu(brain_dir, None, ()) == []


def test_bot_doc_files_reads_the_agent_documents_section(tmp_path, monkeypatch):
    brain_dir = _brain(tmp_path)
    bot_meta = {
        'assets': {
            'files': [
                {'id': '1', 'path': 'sources/bang-gia.md'},
                {'id': '2', 'path': '../../etc/passwd'},
                {'id': '3', 'path': 'sources/doi-tra.md', 'pinned': True},
            ]
        }
    }
    monkeypatch.setitem(chatbot_runtime._deps, 'read_agent', lambda brain, slug: (bot_meta, ''))
    monkeypatch.setitem(chatbot_runtime._deps, 'brain_root', lambda brain: str(brain_dir))
    bot_cfg = {'id': 'b1', 'brain': 'brain', 'agent': {'brain': 'brain', 'slug': 'ban-hang'}}
    assert sorted(chatbot_runtime.bot_doc_files(bot_cfg)) == [
        'sources/bang-gia.md',
        'sources/doi-tra.md',
    ]
    assert chatbot_runtime.bot_doc_files({'id': 'b2', 'brain': 'brain'}) == ()


def test_doc_tools_read_the_bot_of_the_turn_and_fail_closed_without_one(tmp_path, monkeypatch):
    brain_dir = _brain(tmp_path)
    grounding.xoa_cache()
    _tools, route = chatbot_doc_tools.build(brain_dir)
    seen_partners = []

    def files_of(bot_id, partner=''):
        seen_partners.append(partner)
        return ('sources/bang-gia.md',) if bot_id == 'b1' else ()

    monkeypatch.setattr(chatbot_runtime, 'bot_doc_files_by_id', files_of)

    def call_tool(name, args, bot_id, partner=''):
        turn_ctx = turn_context.make('zalo_personal', chat_id='5')
        if bot_id:
            turn_ctx['bot_id'] = bot_id
        if partner:
            turn_ctx['bot_partner'] = partner
        tok = turn_context.bind(turn_ctx)
        try:
            return asyncio.run(route[name]['call'](args))
        finally:
            turn_context.reset(tok)

    # A chat the owner handed to another partner reads that partner's documents.
    seen_partners.clear()
    assert 'sources/bang-gia.md' in call_tool('naota_docs_list', {}, 'b1', partner='tu-van')
    assert seen_partners and set(seen_partners) == {'tu-van'}
    docs_listed = call_tool('naota_docs_list', {}, 'b1')
    assert (
        'sources/bang-gia.md' in docs_listed
        and 'doi-tra' not in docs_listed
        and 'Daily Log' not in docs_listed
    )
    assert 'ERROR' in call_tool('naota_docs_read', {'path': '01 - Daily Log/2026-11-09.md'}, 'b1')
    assert '120 nghìn' in call_tool('naota_docs_read', {'path': 'sources/bang-gia.md'}, 'b1')
    assert 'chưa có tài liệu' in call_tool('naota_docs_list', {}, '')
    assert 'Không có đoạn' in call_tool('naota_docs_search', {'query': 'nước mắm giá'}, '')


def test_every_bot_call_site_passes_the_agent_files():
    runtime_src = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
    # Every call site passes the bot's own (agent) files, whatever the local name of that list.
    files_var = r'(\w+) = (?:await asyncio\.to_thread\(bot_doc_files, cfg\)|bot_doc_files\(cfg\))'
    names = set(re.findall(files_var, runtime_src))
    assert names, 'the agent files are read with bot_doc_files(cfg)'
    alt = '|'.join(map(re.escape, names))
    assert re.search(
        r"chatbot_grounding\.thu_thap, root, text, 4, linked\[(['\"])docs\1\], chat_id, ("
        + alt
        + r')\s*\)',
        runtime_src,
    )
    assert re.search(
        r'chatbot_doc_tools\.table_of_contents, root, chatbot_doc_tools\.INDEX_MAX, chat_id,\s*('
        + alt
        + r')\b',
        runtime_src,
    )
    assert re.search(
        r'chatbot_grounding\.chi_muc\(root, None, (' + alt + r')\)', runtime_src
    ) and re.search(r'has_scoped_docs\(root, (' + alt + r')\)', runtime_src)
    assert 'list_doc_titles(root)' not in runtime_src
    tools = (SERVER / 'chatbot_doc_tools.py').read_text(encoding='utf-8')
    assert tools.count('turn_files()') >= 3


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
