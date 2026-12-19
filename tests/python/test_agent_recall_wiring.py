"""How agent recall plugs into the prompts an assistant sees.

Run offline (no network, no engine): python tests/python/test_agent_recall_wiring.py

Once an assistant's memory grows large, the system prompt keeps only the owner's rules plus a
map of the memory, and the passages that match the incoming message are prepended to that
message on every channel (dashboard, Telegram/CLI, workflow steps, team turns). Those passages
are stripped again before the message is saved. A memory that stays small leaves the prompt
exactly as it was.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-recall-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-recall-brains-')
# Keep the enrichment pass from calling a model in the background.
os.environ['NAOTA_AGENT_RECALL_ENRICH'] = '0'

import main  # noqa: E402
import agent_recall  # noqa: E402
import chat_recall  # noqa: E402
import team_runner  # noqa: E402

BRAIN = 'brain'
AGENT = 'lcx'
failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_agent_card():
    folder = main._agents_dir(BRAIN)
    folder.mkdir(parents=True, exist_ok=True)
    card = '---\nname: LCX\nrole: Bán nước mắm\nskills: []\n---\nTrả lời khách.\n'
    (folder / f'{AGENT}.md').write_text(card, encoding='utf-8')


def memory_path():
    folder = main._brain_memory_dir(BRAIN) / 'agents' / AGENT
    folder.mkdir(parents=True, exist_ok=True)
    return folder / 'MEMORY.md'


def prompt_with_recall(flag):
    os.environ['NAOTA_AGENT_RECALL'] = flag
    return main._agent_chat_prompt(BRAIN, AGENT)


def regular_customers(count):
    """One heading per customer, so the memory splits into many small passages."""
    entries = []
    for n in range(count):
        entries.append(
            f'## Khách quen {n}\n- Chị Hoa {n} ở quận {n % 12}, hay mua thùng {n % 5} chai.\n\n'
        )
    return ''.join(entries)


write_agent_card()
memory = memory_path()

# Section 1: a small memory must not change the prompt at all.
short_memory = (
    '## Luật chủ dặn\n- Nhắn Zalo thì không dùng markdown.\n\n'
    '## Bảng giá\n- Chai 500ml giá đại lý 85.000đ.\n'
)
memory.write_text(short_memory, encoding='utf-8')
prompt_off = prompt_with_recall('0')
prompt_on = prompt_with_recall('1')
check('small memory: the prompt is identical with recall on or off', prompt_off == prompt_on)
check(
    'small memory: no recall block',
    main._agent_recall_block(BRAIN, AGENT, 'giá đại lý') == '',
)

# Section 2: a large memory keeps rules and a map, and serves facts per message.
long_memory = short_memory + regular_customers(400)
memory.write_text(long_memory, encoding='utf-8')
system_prompt = main._agent_chat_prompt(BRAIN, AGENT)
check(
    "large memory: the owner's rule is in the system prompt",
    'Nhắn Zalo thì không dùng markdown' in system_prompt,
)
check(
    'large memory: knowledge is not preloaded',
    '85.000' not in system_prompt and 'Chị Hoa 377' not in system_prompt,
)
has_map = 'Memory map' in system_prompt
has_tool_note = 'naota_recall' in system_prompt and 'agent=`lcx`' in system_prompt
check('large memory: the map and the naota_recall note are there', has_map and has_tool_note)
check(
    'large memory: the prompt is far smaller than the memory',
    len(system_prompt) < len(long_memory) // 2,
)

question = 'chị Hoa 377 ở quận mấy'
recalled = main._agent_recall_block(BRAIN, AGENT, question)
check(
    'recall block for a matching message',
    recalled.startswith(agent_recall.RECALL_HEAD) and 'Chị Hoa 377' in recalled,
)
unrelated = main._agent_recall_block(BRAIN, AGENT, 'em có tạo được ảnh không')
check('no block for an unrelated message', unrelated == '')

# Section 3: saved history only ever holds what the user typed.
sent_to_engine = recalled + question
check('strip removes the block', chat_recall.strip_block(sent_to_engine) == question)
chat_block = chat_recall.block([{'title': 'cũ', 'snippet': 'x' * 30}])
chat_first = chat_block + sent_to_engine
agent_first = recalled + chat_block + question
check(
    'strip removes both recall blocks in either order',
    chat_recall.strip_block(chat_first) == question
    and chat_recall.strip_block(agent_first) == question,
)

# Section 4: a terse follow-up reuses the message before it as the search text.
follow_up = agent_recall.query_for_turn(
    'còn quận thì sao?', ['chị Hoa 377 mua gì', 'còn quận thì sao?']
)
check('a short follow-up searches with the previous message', 'Hoa 377' in follow_up)
standalone = 'chị Hoa 377 mua thùng mấy chai'
check(
    'a full question searches on its own',
    agent_recall.query_for_turn(standalone, ['x y']) == standalone,
)

# Section 5: workflow steps and team members get the same recall.
_, step_prompt, _, _ = main._workflow_agent_helpers(BRAIN, None)
check(
    "the step runner can ask for an agent's recall",
    'Chị Hoa 377' in step_prompt.recall(AGENT, 'chị Hoa 377'),
)


class _RecallOnlyRunner(team_runner.TeamRunner):
    def __init__(self, recall_fn):
        # Skip the real constructor: _recall reads nothing but this attribute.
        self.recall_block = recall_fn


def fake_recall(brain, key, query):
    return '[RECALLED MEMORY: x]\n- ' + query + '\n[END RECALLED MEMORY]'


def broken_recall(*_args):
    return 1 / 0


member_text = _RecallOnlyRunner(fake_recall)._recall(
    {'brain_id': 'b'}, 'k', 'body text', {'title': 'Báo giá'}
)
check(
    'team turn: the recall block joins the member prompt',
    member_text.startswith('\n\n[RECALLED MEMORY')
    and 'Báo giá' in member_text
    and 'body text' in member_text,
)
check(
    'team turn: a broken recall costs nothing',
    _RecallOnlyRunner(broken_recall)._recall({'brain_id': 'b'}, 'k', 'x', None) == '',
)

# Section 6: the naota_recall tool itself.
brain_root = main._brain_root(BRAIN)


def call_tool(**args):
    return agent_recall.run_tool(brain_root, args)


found = call_tool(op='search', query='chị Hoa 377', agent=AGENT)
check(
    'tool search finds the passage',
    'Chị Hoa 377' in found and found.startswith('passages') is False,
)
passage_id = int(re.search(r'\[(\d+)\] Khách quen 377', found).group(1))
around = call_tool(op='read', id=passage_id, agent=AGENT)
check(
    'tool read returns the passage and its neighbours',
    'Chị Hoa 377' in around and 'Chị Hoa 376' in around,
)
check('tool: unknown assistant', call_tool(query='x', agent='nobody').startswith('ERROR'))
check('tool: no assistant named and none in the turn', call_tool(query='x').startswith('ERROR'))
check(
    'tool: nothing matching says so',
    'Nothing in the memory' in call_tool(query='tàu vũ trụ sao hoả', agent=AGENT),
)
_, tool_entry = agent_recall.build(brain_root, 'full')
check(
    'tool is read-only and always visible',
    tool_entry['required_mode'] == 'readonly' and tool_entry.get('hat_nhan'),
)
check('tool description has no em dash', '\u2014' not in agent_recall.DESCRIPTION)


# Section 7: if the index blows up, fall back to loading the whole memory.
def exploding_engine():
    raise RuntimeError('boom')


real_engine = main._agent_recall_engine
main._agent_recall_engine = exploding_engine
try:
    fallback_prompt = main._agent_chat_prompt(BRAIN, AGENT)
finally:
    main._agent_recall_engine = real_engine
check('a broken index loads the whole memory', 'Chị Hoa 377' in fallback_prompt)

if failures:
    print(f'\n{len(failures)} FAILED')
    sys.exit(1)
print('\nAll agent_recall_wiring tests passed.')
