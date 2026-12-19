"""Pinning agents/workflows and moving them between groups. Run by hand or in CI:

    python tests/run.py ghim_chuyen_nhom

Requirement: each row of the Assistants and Workflows lists needs four actions to keep a brain
with a few dozen helpers manageable: pin, move into a folder (group), edit, delete.

The first two write frontmatter, so they get their own route. Why NOT `POST /agents` and
`POST /workflows`: those endpoints take the WHOLE content (prompt, skills, steps) and rewrite the
entire file, and having to resend a full prompt just to pin an agent invites data loss.
`POST /capability/meta` reads the file, changes only the keys it is given, and writes it back.

Covered:
- pin / unpin (unpinning must DELETE the key rather than leave `pinned: false`);
- moving groups, an empty group falling back to the default;
- the content (prompt, steps) and every other key left UNTOUCHED;
- an unknown kind / a missing slug gives a clear error and creates no file;
- `pinned` reaches the index so lists can sort by it;
- saving through the editor does NOT drop the pin (unknown keys must survive).

No network.
No em dash characters.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ghim-'))

import main  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


BRAIN = tempfile.mkdtemp(prefix='naota-brain-ghim-')
brain_path = Path(BRAIN)
for folder in ('agents', 'workflows'):
    (brain_path / folder).mkdir(parents=True, exist_ok=True)

PROMPT = 'Bạn là người viết bài. Giữ giọng gần gũi.'
AGENT_FILE = brain_path / 'agents' / 'nguoi-viet.md'
AGENT_FILE.write_text(
    '---\n'
    'type: agent\n'
    'name: Người viết\n'
    'slug: nguoi-viet\n'
    'role: viết bài\n'
    'group: Marketing\n'
    'skills:\n'
    '  - viet-email\n'
    'model: claude-sonnet-4\n'
    '---\n' + PROMPT + '\n',
    encoding='utf-8',
)
WORKFLOW_FILE = brain_path / 'workflows' / 'viet-bai.md'
WORKFLOW_FILE.write_text(
    '---\n'
    'type: workflow\n'
    'name: Viết bài\n'
    'slug: viet-bai\n'
    'status: active\n'
    'group: Content\n'
    'steps:\n'
    '  - agent: nguoi-viet\n'
    '    task: viết bản thảo\n'
    '---\n'
    'mô tả quy trình\n',
    encoding='utf-8',
)


def set_meta(kind, slug, pinned=None, group=None):
    """Call the endpoint the way FastAPI would: a key not sent is None, NOT a Form(...) object.

    Calling a FastAPI handler directly leaves `Form(...)` (truthy) as the default, so the
    "not sent means leave alone" branch would misread it. The endpoint already maps it to None;
    this is the other half of the same lesson.
    """
    return asyncio.run(
        main.capability_meta(kind=kind, slug=slug, brain=BRAIN, pinned=pinned, group=group)
    )


def agent_meta():
    return main._read_md(AGENT_FILE)[0]


def agent_body():
    return main._read_md(AGENT_FILE)[1]


def workflow_meta():
    return main._read_md(WORKFLOW_FILE)[0]


# Part 1: pin and unpin.
reply = set_meta('agent', 'nguoi-viet', pinned='1')
check('pinning an agent returns ok with the state', reply.get('ok') and reply.get('pinned') is True)
check('the pin is written to the frontmatter', agent_meta().get('pinned') is True)
check(
    'pinning does NOT touch the file body (prompt intact)', 'Bạn là người viết bài' in agent_body()
)
meta = agent_meta()
check(
    'pinning does NOT touch other keys',
    meta.get('role') == 'viết bài'
    and meta.get('skills') == ['viet-email']
    and meta.get('model') == 'claude-sonnet-4',
)
check('pinning does NOT change the group', meta.get('group') == 'Marketing')

reply = set_meta('agent', 'nguoi-viet', pinned='0')
check(
    'unpinning DELETES the key instead of leaving pinned: false',
    reply.get('pinned') is False and 'pinned' not in agent_meta(),
)

check(
    'a workflow can be pinned too',
    set_meta('workflow', 'viet-bai', pinned='true').get('pinned') is True,
)
steps = workflow_meta().get('steps') or []
check(
    'pinning a workflow leaves its steps alone',
    len(steps) == 1 and workflow_meta()['steps'][0]['agent'] == 'nguoi-viet',
)

# Part 2: moving between groups.
reply = set_meta('agent', 'nguoi-viet', group='Sales')
check(
    'an agent moves group', reply.get('group') == 'Sales' and agent_meta().get('group') == 'Sales'
)
check('moving group leaves the file body alone', 'Bạn là người viết bài' in agent_body())
reply = set_meta('agent', 'nguoi-viet', group='   ')
# (agent-tags) Agents use tags now. An old client sending an empty group ("back to Ungrouped")
# means dropping the tags: the file gets `tags: []` and loses its mirrored `group`, while the API
# still answers "Chung" for old pages.
meta = agent_meta()
check(
    'an empty group falls back to the default group',
    reply.get('group') == main.NHOM_MAC_DINH and meta.get('tags') == [] and 'group' not in meta,
)
set_meta('workflow', 'viet-bai', group='Operations')
check('a workflow moves group', workflow_meta().get('group') == 'Operations')

# Sending BOTH at once also works (a menu may do it in one go).
set_meta('agent', 'nguoi-viet', pinned='1', group='Content')
meta = agent_meta()
check('pin and group sent together', meta.get('pinned') is True and meta.get('group') == 'Content')

# A key that is NOT sent is NOT touched.
set_meta('agent', 'nguoi-viet', group='Content')
check('omitting `pinned` keeps the pin', agent_meta().get('pinned') is True)

# Part 3: bad input.
reply = set_meta('agent', 'khong-co-that', pinned='1')
check(
    'a missing slug gives 404 and creates NO file',
    getattr(reply, 'status_code', 0) == 404
    and not (brain_path / 'agents' / 'khong-co-that.md').exists(),
)
reply = set_meta('skill', 'nguoi-viet', pinned='1')
check('an unknown kind gives 400', getattr(reply, 'status_code', 0) == 400)

# Part 4: pinned reaches the index.
agents = main.agents_index(BRAIN)
workflows = main.workflows_index(BRAIN)
check(
    'agents_index returns pinned (so the list can sort)',
    agents and agents[0]['slug'] == 'nguoi-viet' and agents[0]['pinned'] is True,
)
check(
    'workflows_index returns pinned',
    workflows and workflows[0]['slug'] == 'viet-bai' and workflows[0]['pinned'] is True,
)

# Part 5: saving through the editor does NOT drop the pin.
# The real trap: save_agent/save_workflow used to rebuild the meta FROM SCRATCH out of the form
# fields, so every Save wiped any key written elsewhere. Pin, fix one word of the prompt, and the
# pin was gone without a word.
# EVERY parameter is passed, the same Form(...) lesson as above: leave one out and it enters the
# function as an object instead of a string.
asyncio.run(
    main.save_agent(
        name='Người viết',
        role='viết bài',
        skills='viet-email',
        model='claude-sonnet-4',
        slug='nguoi-viet',
        prompt=PROMPT,
        brain=BRAIN,
        model_provider='',
        group='Content',
        avatar_shape=None,
        avatar_palette=None,
    )
)
check('saving an agent in the editor keeps the pin', agent_meta().get('pinned') is True)
asyncio.run(
    main.save_workflow(
        name='Viết bài',
        description='mô tả quy trình',
        steps='[{"agent": "nguoi-viet", "task": "viết bản thảo"}]',
        status='active',
        slug='viet-bai',
        brain=BRAIN,
        group='Operations',
    )
)
check('saving a workflow in the editor keeps the pin', workflow_meta().get('pinned') is True)

if failed_checks:
    print(f'\nFAIL {len(failed_checks)} muc: ' + ', '.join(failed_checks))
    sys.exit(1)
print('\nOK - test_ghim_chuyen_nhom: tat ca pass')
