"""A bot reads its Agent's documents, never the whole brain.

    python tests/run.py bot_agent_docs      (no network)

A bot's documents used to be every .md/.txt file in its brain (operating folders aside), so a bot
on the owner's main brain could quote any private note to a customer, and every question walked
the whole brain. Now they are: the files listed in the Documents section of the bot's Agent, the
chat-scoped folder `rieng-theo-nhom/`, and the Google files linked from the Agent (unchanged). No
bot on the turn, no Agent, or an Agent without files means no shared document."""

from _paths import SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import re
from pathlib import Path

import chatbot_doc_tools
import chatbot_grounding
import chatbot_runtime
import turn_context

BRAIN_FILES = {
    'sources/bang-gia.md': '# Bảng giá\nNước mắm 40 độ giá 120 nghìn một chai.\n',
    'sources/doi-tra.md': '# Đổi trả\nĐổi trả trong 7 ngày.\n',
    '01 - Daily Log/2026-11-09.md': '# Nhật ký\nDoanh thu hôm nay 9 triệu, khách VIP tên Lan.\n',
    'wiki/chien-luoc.md': (
        '---\nchat_scope: 999\n---\n# Chiến lược giá\nGiá vốn chai 40 độ 55 nghìn.\n'
    ),
    'memory/facts/x.md': '# Ký ức\nbí mật\n',
    'rieng-theo-nhom/42/hop-dong.md': '# Hợp đồng\nKhách 42 đặt cọc 2 triệu.\n',
    'outside.md': '# Ngoài\nkhông được thấy\n',
}

AGENT_FILES = (
    'sources/bang-gia.md',
    'sources/doi-tra.md',
    'memory/facts/x.md',
    '../escape.md',
    'wiki/chien-luoc.md',
)
SHARED = ['sources/bang-gia.md', 'sources/doi-tra.md']


def make_brain(tmp_path: Path) -> Path:
    brain = tmp_path / 'brain'
    for relative, text in BRAIN_FILES.items():
        target = brain / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    return brain


def found_anything(brain, question, **options):
    return chatbot_grounding.thu_thap(brain, question, **options)['co']


def test_documents_are_the_agent_files_plus_the_chat_folder(tmp_path):
    brain = make_brain(tmp_path)
    (tmp_path / 'escape.md').write_text('# Thoát\nngoài brain\n', encoding='utf-8')
    # memory/ stays an operating folder even when listed, `..` never leaves the brain, and a pinned
    # `chat_scope` file stays private to its own chat.
    documents = chatbot_grounding.ds_tai_lieu
    assert documents(brain, None, AGENT_FILES) == SHARED
    assert documents(brain, '42', AGENT_FILES) == SHARED + ['rieng-theo-nhom/42/hop-dong.md']
    assert documents(brain, '999', AGENT_FILES) == SHARED + ['wiki/chien-luoc.md']
    everything = documents(brain, None)
    assert '01 - Daily Log/2026-11-09.md' in everything
    assert 'outside.md' in everything


def test_search_never_reaches_a_note_that_is_not_the_agents(tmp_path):
    brain = make_brain(tmp_path)
    chatbot_grounding.xoa_cache()
    private_question = 'doanh thu hôm nay khách VIP'
    assert found_anything(brain, private_question, files=AGENT_FILES) is False
    assert found_anything(brain, private_question) is True
    price = chatbot_grounding.thu_thap(brain, 'giá nước mắm 40 độ một chai', files=AGENT_FILES)
    assert price['co'] and price['nguon'] == ['sources/bang-gia.md']
    contract_question = 'đặt cọc hợp đồng'
    assert found_anything(brain, contract_question, chat_id='42', files=AGENT_FILES) is True
    assert found_anything(brain, contract_question, chat_id='7', files=AGENT_FILES) is False
    assert chatbot_grounding.ds_tai_lieu(brain, None, ()) == []


def test_bot_doc_files_follows_the_agent_documents_list(tmp_path, monkeypatch):
    brain = make_brain(tmp_path)
    agent_meta = {
        'assets': {
            'files': [
                {'id': '1', 'path': 'sources/bang-gia.md'},
                {'id': '2', 'path': '../../etc/passwd'},
                {'id': '3', 'path': 'sources/doi-tra.md', 'pinned': True},
            ]
        }
    }
    monkeypatch.setitem(chatbot_runtime._deps, 'read_agent', lambda brain, slug: (agent_meta, ''))
    monkeypatch.setitem(chatbot_runtime._deps, 'brain_root', lambda name: str(brain))
    with_agent = {'id': 'b1', 'brain': 'brain', 'agent': {'brain': 'brain', 'slug': 'ban-hang'}}
    assert sorted(chatbot_runtime.bot_doc_files(with_agent)) == SHARED
    assert chatbot_runtime.bot_doc_files({'id': 'b2', 'brain': 'brain'}) == ()


def test_doc_tools_use_the_turns_bot_and_share_nothing_without_one(tmp_path, monkeypatch):
    brain = make_brain(tmp_path)
    chatbot_grounding.xoa_cache()
    _, tool_routes = chatbot_doc_tools.build(brain)
    partners_asked = []

    def files_for_bot(bot_id, partner=''):
        partners_asked.append(partner)
        return ('sources/bang-gia.md',) if bot_id == 'b1' else ()

    monkeypatch.setattr(chatbot_runtime, 'bot_doc_files_by_id', files_for_bot)

    def run_tool(name, args, bot_id, partner=''):
        context = turn_context.make('zalo_personal', chat_id='5')
        if bot_id:
            context['bot_id'] = bot_id
        if partner:
            context['bot_partner'] = partner
        token = turn_context.bind(context)
        try:
            return asyncio.run(tool_routes[name]['call'](args))
        finally:
            turn_context.reset(token)

    # When the owner hands a chat to another partner, that partner's documents are the ones read.
    partners_asked.clear()
    assert 'sources/bang-gia.md' in run_tool('naota_docs_list', {}, 'b1', partner='tu-van')
    assert partners_asked and set(partners_asked) == {'tu-van'}
    listing = run_tool('naota_docs_list', {}, 'b1')
    assert 'sources/bang-gia.md' in listing
    assert 'doi-tra' not in listing and 'Daily Log' not in listing
    assert 'ERROR' in run_tool('naota_docs_read', {'path': '01 - Daily Log/2026-11-09.md'}, 'b1')
    assert '120 nghìn' in run_tool('naota_docs_read', {'path': 'sources/bang-gia.md'}, 'b1')
    assert 'chưa có tài liệu' in run_tool('naota_docs_list', {}, '')
    assert 'Không có đoạn' in run_tool('naota_docs_search', {'query': 'nước mắm giá'}, '')


def test_each_call_site_in_the_bot_hands_over_the_agent_files():
    runtime_source = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
    # Every call site passes the bot's own (Agent) files, whatever that list is called locally.
    assignment = r'(\w+) = (?:await asyncio\.to_thread\(bot_doc_files, cfg\)|bot_doc_files\(cfg\))'
    local_names = set(re.findall(assignment, runtime_source))
    assert local_names, 'the agent files are read with bot_doc_files(cfg)'
    any_name = '(' + '|'.join(map(re.escape, local_names)) + ')'
    call_patterns = (
        r"chatbot_grounding\.thu_thap, root, text, 4, linked\[(['\"])docs\1\], chat_id, "
        + any_name
        + r'\s*\)',
        r'chatbot_doc_tools\.table_of_contents, root, chatbot_doc_tools\.INDEX_MAX, chat_id,\s*'
        + any_name
        + r'\b',
        r'chatbot_grounding\.chi_muc\(root, None, ' + any_name + r'\)',
        r'has_scoped_docs\(root, ' + any_name + r'\)',
    )
    for pattern in call_patterns:
        assert re.search(pattern, runtime_source), pattern
    assert 'list_doc_titles(root)' not in runtime_source
    tool_source = (SERVER / 'chatbot_doc_tools.py').read_text(encoding='utf-8')
    assert tool_source.count('turn_files()') >= 3


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
