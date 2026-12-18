"""A chat assistant on an API engine can build agents and workflows, and explains missing account
connectors.

    python tests/run.py agent_chat_api_engine      (no network, no engine)

The bug: with the Anthropic API or the OpenAI API as the chat model, an assistant (a) claimed it
could not create agents or workflows, or give an agent its own model, and (b) claimed it had no
browser-control tool, while the same request worked on Claude Code. Two causes:

1. `_agent_chat_prompt` leaves CLAUDE.md and the "LỚP AGENTIC" block out on purpose, and those were
   the only places that named the agent and workflow paths. Claude Code copes (it runs inside the
   brain and loads naota-builder itself); an API engine knows only its prompt.
2. Browser control came from a connector on the owner's Claude account (claude.ai). Those exist
   only on Claude Code, and `naota_connections` on an API engine did not list them, so the model
   had nothing true to say."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agapi-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-agapi-brains-')

import main  # noqa: E402
import mcp_hub  # noqa: E402

failed = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


# Part 1: the assistant's chat prompt tells it where and how to build agents and workflows.
agents_folder = main._agents_dir('brain')
agents_folder.mkdir(parents=True, exist_ok=True)
(agents_folder / 'emma.md').write_text(
    '---\nname: Emma\nrole: COO\nskills: []\n---\nRun operations.\n', encoding='utf-8'
)
prompt = main._agent_chat_prompt('brain', 'emma')

record('names the absolute agents/ path', f"{main._agents_dir('brain')}/<slug>.md" in prompt)
record('names the absolute workflows/ path', f"{main._workflows_dir('brain')}/<slug>.md" in prompt)
record('names the skills/ path', f"{main._skills_dir('brain')}/<slug>/SKILL.md" in prompt)
record(
    'tells it to load the naota-builder template first',
    'naota-builder' in prompt and 'naota_use_skill' in prompt,
)
record(
    "gives the way to set an assistant's model on every engine",
    'naota_team' in prompt
    and 'set_agent_model' in prompt
    and 'create_agent' in prompt
    and 'model_provider' in prompt,
)
record(
    'still not the whole of CLAUDE.md (persona chat stays lean)',
    'SWAPPABLE BRAIN' not in prompt and '# === LỚP AGENTIC' not in prompt,
)
record('no em dash in the new block', '\u2014' not in main._agent_builder_block('brain'))


# Part 2: on an API engine, naota_connections names the connectors of the user's Claude account
# (they exist but this engine cannot call them), so the assistant can explain what is missing.
mcp_hub._ambient_cache.update(
    servers=[{'name': 'Composio_MCP', 'url': ''}], ts=10**12, refreshing=False
)

owner_conns = json.loads(mcp_hub._connections_json(include_ambient=False, owner_chat=True))
claude_accounts = [conn for conn in owner_conns if conn.get('source') == 'claude_account']
record(
    'API engine, owner chat: the Claude-account connector is listed',
    [conn['connector'] for conn in claude_accounts] == ['Composio_MCP'],
)
record(
    '... marked not usable on this turn',
    claude_accounts and claude_accounts[0].get('dung_duoc_o_luot_nay') is False,
)
record(
    '... with the two real fixes (connect it in Naota, or switch to Claude Code)',
    claude_accounts
    and 'trang Kết nối' in claude_accounts[0]['ly_do']
    and 'Claude Code' in claude_accounts[0]['ly_do'],
)

bot_conns = json.loads(mcp_hub._connections_json(include_ambient=False, owner_chat=False))
record(
    "CANARY: a customer-facing bot does not learn the owner's account connectors",
    not any(conn.get('source') == 'claude_account' for conn in bot_conns),
)

claude_conns = json.loads(mcp_hub._connections_json(include_ambient=True, owner_chat=True))
claude_rows = [conn for conn in claude_conns if conn.get('source') == 'claude_account']
record(
    'Claude engine keeps the old entry (call the native tool directly)',
    len(claude_rows) == 1
    and 'goi_the_nao' in claude_rows[0]
    and 'dung_duoc_o_luot_nay' not in claude_rows[0],
)

_hub_src = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
record(
    'CANARY: the naota_connections tool passes the owner-chat flag',
    '_connections_json(include_ambient, hidden, bo_qua, owner_chat=staging)' in _hub_src,
)


# Part 3: the naota-builder agent template carries model_provider.
builder_skill = (ROOT / '.claude' / 'skills' / 'naota-builder' / 'SKILL.md').read_text(
    encoding='utf-8'
)
agent_template = builder_skill[
    builder_skill.index('### Agent ->') : builder_skill.index('### Skill ->')
]
record('agent template has a model_provider line', '\nmodel_provider:' in agent_template)
record('agent template points at naota_team set_agent_model', 'set_agent_model' in agent_template)

print()
if failed:
    print(f'{len(failed)} test FAILED: ' + ', '.join(failed))
    sys.exit(1)
print('All agent_chat_api_engine tests passed.')
