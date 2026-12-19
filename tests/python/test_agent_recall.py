"""Agent recall: a large assistant memory is searched per question instead of loaded whole.

Run with: python -m pytest tests/python/test_agent_recall.py
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import re
import time

import pytest

import agent_recall

OWNER_RULES = (
    '## Luật chủ dặn\n'
    '- Nhắn Zalo thì không dùng markdown.\n'
    '- Xưng em, gọi khách là anh chị.\n'
)
PRICE_LIST = (
    '## Bảng giá nước mắm\n'
    '- Chai 500ml cá cơm 40 độ đạm: giá đại lý 85.000đ, giá lẻ 110.000đ.\n'
    '- Thùng 12 chai được chiết khấu 5%.\n'
)
SHIPPING = (
    '## Giao hàng\n'
    '- Phí ship nội thành 20.000đ, đơn trên 500.000đ miễn phí.\n'
    '- Đổi trả trong 7 ngày nếu chai vỡ, khách gửi ảnh.\n'
)
PROMPT_CEILING = agent_recall.CORE_MAX + agent_recall.MAP_MAX + 200
NOTE_PATTERN = r'<note n="(\d+)"[^>]*>\n(.*?)\n</note>'


def customer_notes(count):
    notes = []
    for n in range(count):
        notes.append(
            f'## Ghi chú {n}\n- Khách {n} thích món kho rim, đã mua {n} lần trong tháng.\n\n'
        )
    return ''.join(notes)


def large_memory(extra=''):
    """Intro, rules, price list and shipping, then enough notes to cross the size line."""
    parts = [
        'Bạn là trợ lý bán hàng LCX.\n\n',
        OWNER_RULES,
        '\n',
        PRICE_LIST,
        '\n',
        SHIPPING,
        '\n',
        extra,
        customer_notes(300),
    ]
    return ''.join(parts)


def file_stamp(path):
    info = path.stat()
    return f'{info.st_mtime_ns}:{info.st_size}'


def must_not_read():
    return 1 / 0


@pytest.fixture
def recall(tmp_path):
    engine = agent_recall.AgentRecall(tmp_path)
    yield engine
    engine.index.close()


def test_text_is_folded_and_split_into_search_words():
    assert agent_recall.normalize('Giá ĐẠI lý') == 'gia dai ly'
    filler_only = agent_recall.terms('em có tạo được ảnh không')
    assert filler_only == ['tao'], 'pronouns and filler are not search words'
    assert agent_recall.terms('giá sỉ nước mắm') == ['gia', 'si', 'nuoc', 'mam']


def test_a_small_memory_is_passed_through(recall):
    memory = 'Bạn là trợ lý.\n\n' + OWNER_RULES + PRICE_LIST
    prepared = recall.prepare('b::small', memory)
    assert prepared.plan.whole and not prepared.indexed
    assert prepared.memory_text == memory, 'byte for byte the old behaviour'
    assert recall.recall(prepared, 'giá đại lý')[0] == ''
    assert not recall.index.path.exists(), 'a small assistant never creates the index file'


def test_rules_stay_in_the_prompt_and_facts_come_on_demand(recall):
    memory = large_memory()
    assert len(memory) > agent_recall.MIN_CHARS
    prepared = recall.prepare('b::lcx', memory)
    prompt = prepared.memory_text
    assert (
        'Nhắn Zalo thì không dùng markdown' in prompt
    ), 'an owner rule is there whatever the question'
    assert 'Bạn là trợ lý bán hàng LCX' in prompt, 'the opening text is part of the constitution'
    assert '85.000' not in prompt, 'knowledge is not preloaded'
    names_topics = 'Memory map' in prompt and 'Bảng giá nước mắm' in prompt
    assert names_topics, 'the map names what can be looked up'
    assert len(prompt) < PROMPT_CEILING

    price_block, price_hits = recall.recall(prepared, 'giá đại lý chai 500ml bao nhiêu')
    assert '85.000' in price_block and price_block.startswith('[RECALLED MEMORY')
    assert price_hits[0].title == 'Bảng giá nước mắm'
    ship_block, _ = recall.recall(prepared, 'phí ship đơn 600 nghìn')
    assert 'miễn phí' in ship_block and '85.000' not in ship_block

    off_topic = recall.recall(prepared, 'em có tạo được ảnh không')[0]
    assert off_topic == '', 'an unrelated question loads nothing'
    rules_again = recall.recall(prepared, 'Zalo markdown')[0]
    assert rules_again == '', 'rules already in the prompt are not recalled twice'


def test_a_query_without_accents_still_matches(recall):
    prepared = recall.prepare('b::lcx', large_memory())
    assert '85.000' in recall.recall(prepared, 'gia dai ly')[0]


def test_rules_past_the_cap_are_flagged_and_searchable(recall):
    rule_lines = [
        f'- Quy định số {n}: khi khách hỏi về sản phẩm mã SP{n:04d} thì báo kho trước khi chốt.\n'
        for n in range(400)
    ]
    memory = large_memory('## Luật bán hàng\n' + ''.join(rule_lines))
    prepared = recall.prepare('b::rules', memory)
    assert prepared.plan.overflow, 'rules beyond the cap are not dropped silently'
    assert len(prepared.plan.core) <= agent_recall.CORE_MAX
    assert 'Nhắn Zalo thì không dùng markdown' in prepared.memory_text
    assert 'did not fit above' in prepared.memory_text
    block, hits = recall.recall(prepared, 'sản phẩm SP0390')
    assert 'SP0390' in block and hits[0].kind == 'rule'
    assert recall.constitution_overflow(memory) > 0
    assert recall.constitution_overflow(large_memory()) == 0


def test_a_section_marked_always_loaded_is_kept(recall):
    greeting = "## Cách chào khách (luôn nạp)\n- Mở đầu bằng 'Dạ LCX xin chào'.\n\n"
    prepared = recall.prepare('b::mark', large_memory(greeting))
    assert 'Dạ LCX xin chào' in prepared.memory_text


def test_only_changed_sources_are_reindexed(recall, tmp_path):
    price_doc = tmp_path / 'bang-gia.md'
    price_doc.write_text('# Bảng giá\nCombo quà Tết giá 450.000đ.\n', encoding='utf-8')
    process_doc = tmp_path / 'quy-trinh.md'
    process_doc.write_text('# Quy trình\nĐóng gói hai lớp xốp.\n', encoding='utf-8')
    documents = [('bang-gia.md', price_doc), ('quy-trinh.md', process_doc)]
    memory = large_memory()

    recall.prepare('b::inc', memory, documents)
    emptied = recall.index.sync('b::inc', [])
    assert emptied == {'changed': 0, 'removed': 3}, 'sanity: three sources were indexed'

    recall._cache.clear()
    first = recall.prepare('b::inc', memory, documents)
    assert (
        recall.prepare('b::inc', memory, documents) is first
    ), 'an unchanged assistant is served from the cache'

    # Same fingerprints as the indexer would compute: none of the loaders may run.
    memory_key = (
        agent_recall.SCHEMA_VERSION
        + str(agent_recall.CORE_MAX)
        + str(agent_recall.min_chars())
        + memory
    )
    unchanged = [
        agent_recall.Source('memory', agent_recall._sha(memory_key), must_not_read),
        agent_recall.Source('bang-gia.md', file_stamp(price_doc), must_not_read),
        agent_recall.Source('quy-trinh.md', file_stamp(process_doc), must_not_read),
    ]
    resynced = recall.index.sync('b::inc', unchanged)
    assert resynced == {'changed': 0, 'removed': 0}, 'nothing re-read when nothing changed'

    time.sleep(0.01)
    price_doc.write_text('# Bảng giá\nCombo quà Tết giá 520.000đ.\n', encoding='utf-8')
    recall.prepare('b::inc', memory, documents)
    block, _ = recall.recall(first, 'combo quà tết giá')
    assert '520.000' in block and '450.000' not in block


def test_documents_are_searchable_beside_a_small_memory(recall, tmp_path):
    guide = tmp_path / 'huong-dan.md'
    guide.write_text(
        '# Hướng dẫn\n## Pha nước chấm\nMột muỗng mắm, hai muỗng đường, chanh và tỏi ớt.\n',
        encoding='utf-8',
    )
    prepared = recall.prepare('b::docs', 'Bạn là trợ lý.', [('huong-dan.md', guide)])
    assert prepared.memory_text == 'Bạn là trợ lý.', 'a small memory stays whole'
    block, hits = recall.recall(prepared, 'cách pha nước chấm')
    assert 'hai muỗng đường' in block and hits[0].kind == 'doc'


def test_one_assistant_cannot_see_another(recall):
    recall.prepare('b::one', large_memory())
    stranger = recall.prepare('b::two', 'x' * 13000)
    assert recall.recall(stranger, 'giá đại lý')[0] == ''
    own_hits = recall.recall(recall.prepare('b::one', large_memory()), 'giá đại lý')[1]
    assert recall.index.get('b::two', own_hits[0].id) == []


def test_enrichment_adds_other_words_for_a_note(recall):
    prepared = recall.prepare('b::syn', large_memory())
    before = recall.recall(prepared, 'lấy buôn')[0]
    assert before == '', 'before enrichment the word is nowhere in the memory'
    prompts_seen = []

    def fake_model(system, prompt):
        prompts_seen.append(prompt)
        replies = []
        for number, body in re.findall(NOTE_PATTERN, prompt, re.S):
            is_wholesale = 'đại lý' in body
            replies.append(
                {
                    'n': int(number),
                    'questions': ['giá sỉ bao nhiêu'] if is_wholesale else [],
                    'aliases': ['giá sỉ', 'giá buôn'] if is_wholesale else [],
                    'summary': 'bảng giá',
                }
            )
        return '```json\n' + json.dumps(replies, ensure_ascii=False) + '\n```'

    enriched = recall.enrich_pending(fake_model, daily=100, max_calls=200)
    assert enriched > 0 and prompts_seen
    after = recall.recall(prepared, 'lấy buôn')[0]
    assert '85.000' in after, 'an enriched note is found by another word'
    second_pass = recall.enrich_pending(fake_model, daily=100)
    assert second_pass == 0, 'nothing left: each passage is enriched once'
    assert recall.index.stats('b::syn')['enriched'] > 0


def test_enrichment_stops_at_the_daily_cap(recall):
    recall.prepare('b::cap', large_memory())
    model_calls = []

    def counting_model(system, prompt):
        model_calls.append(1)
        return '[]'

    assert recall.enrich_pending(counting_model, daily=2, max_calls=10) == 0
    assert len(model_calls) == 2, 'two calls, then the cap stops it'


def test_a_passage_that_gets_used_ranks_higher(recall):
    prepared = recall.prepare('b::use', large_memory())
    query = 'khách thích món kho rim'
    lowest = recall.index.search('b::use', query, limit=8)[-1]
    recall.index.record('b::use', [lowest.chunk_hash] * 1, used=True)
    for _round in range(4):
        recall.index.record('b::use', [lowest.chunk_hash], used=True)
    reranked = recall.index.search('b::use', query, limit=8)
    assert (
        reranked[0].chunk_hash == lowest.chunk_hash
    ), 'a passage the model keeps opening ranks higher'
    del prepared


def test_a_very_large_memory_stays_fast(recall):
    customers = [
        f'## Khách hàng {n}\n- Chị Lan {n} ở quận {n % 12}, hay mua combo {n % 7}, số 09{n:08d}.\n\n'
        for n in range(40000)
    ]
    memory = large_memory() + ''.join(customers)
    assert len(memory) > 3_000_000

    started = time.time()
    prepared = recall.prepare('b::big', memory)
    first_build = time.time() - started
    assert len(prepared.memory_text) < PROMPT_CEILING, 'the prompt does not grow with the memory'

    rounds = 10
    started = time.time()
    for _round in range(rounds):
        block, hits = recall.recall(prepared, 'số điện thoại của chị Lan 31337')
    each = (time.time() - started) / rounds
    assert '0900031337' in block
    assert each < 0.25, f'one recall took {each:.3f}s'

    started = time.time()
    recall.prepare('b::big', memory)
    assert time.time() - started < first_build, 'an unchanged memory is not re-indexed'
