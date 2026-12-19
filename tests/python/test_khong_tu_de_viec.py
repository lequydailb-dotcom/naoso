"""Naota must not invent background jobs out of a plan it proposed itself.

    python tests/run.py khong_tu_de_viec

The incident: while the owner and Naota were only discussing a plan in chat, Naota queued a
batch of Kanban jobs on its own ("Áp dụng kế hoạch ramp ... vào Funnel Tripwire", "Cập nhật
timeline dự án ..."). Each job then rang the bell and posted into that same chat when it
finished or got stuck. Nobody had asked for the work, yet the noise was very real.

Root cause: the channel prompt told the model there were only two honest ways out of an
unfinished turn (do it now, or queue it), and the empty-promise detector added a correction
whenever a promise had no job behind it. Both are right for a request FROM THE USER, but
neither said that a plan Naota just made up is not such a request, so queuing felt safest.

The missing clause is guarded in every place a model actually reads it:
  1. the channel block (`channel_context`), injected into every chat turn;
  2. the `naota_task` tool description, read by API engines right when they pick a tool;
  3. `CLAUDE.md`, the base system prompt.
If one of them loses the clause, the engines that take that route get the old behaviour back.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import pathlib
import sys

import channel_context  # noqa: E402

failed_labels = []


def check(label, passed, detail=''):
    """Print one result line and remember the label when it fails."""
    mark = 'ok  ' if passed else 'FAIL'
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(f'       {mark} {label}{suffix}')
    if not passed:
        failed_labels.append(label)


def capture_tool_descriptions(plugin_dir):
    """Load a system plugin and collect the description of every tool it registers."""
    descriptions = {}

    class RecordingContext:
        vault_root = ''

        @staticmethod
        def register_tool(name, desc, fn, schema=None, **kw):
            descriptions[name] = desc

    sys.path.insert(0, str(plugin_dir))
    import plugin as task_plugin  # noqa: E402

    try:
        task_plugin.register(RecordingContext())
    except TypeError:
        # The register_tool signature moved on: fall back to the plugin source so the
        # checks below still look at the real wording instead of going blind.
        descriptions['naota_task'] = (plugin_dir / 'plugin.py').read_text(encoding='utf-8')
    return descriptions


# --- 1. Channel block: added to every chat turn on every engine ---------------------------
block = channel_context.build_channel_block('dashboard', {'session_id': 's-test'}, port=8765)
check('the channel block is built', bool(block), repr(block)[:80])
check(
    'it gates background work on the user asking for it',
    'QUEUE BACKGROUND WORK ONLY WHEN THE USER ASKS FOR IT' in block,
)
check(
    'a plan the user has not approved is called a proposal',
    'they are still proposals' in block,
)
check(
    'it names the self-made job titles seen in the incident',
    'apply the plan above' in block and 'update the timeline' in block,
)
check('an ordinary planning turn creates no job', 'creates NO new job' in block)
check(
    'it explains the cost: every job notifies the bell and the chat',
    'bell' in block and 'notification' in block,
)
check('when unsure it asks before creating', 'ASK ONE QUESTION' in block)

# The older rule must survive: dropping it brings back the empty-promise bug of 0.9.x,
# which is worse than the one fixed here.
check('the ban on empty promises is still there', 'DO NOT PROMISE WHAT YOU CANNOT DO' in block)
check('a real user request can still be queued', 'naota_task' in block)

# --- 2. Tool description: what API engines read when deciding -----------------------------
tool_docs = capture_tool_descriptions(ROOT / 'system' / 'plugins' / 'naota-task')
task_doc = tool_docs.get('naota_task', '')
check('naota_task has a description', bool(task_doc))
check(
    'the description only allows op=add when the user asks',
    'CHỈ op=add khi NGƯỜI DÙNG bảo làm' in task_doc,
)
check(
    'the description forbids queuing a "next step" Naota thought up',
    'bước tiếp theo' in task_doc and 'chưa' in task_doc,
)
check('the description still teaches chat_id so results reach the asker', 'chat_id' in task_doc)

# --- 3. CLAUDE.md: the base system prompt -------------------------------------------------
# test_prompt_budget caps CLAUDE.md at 33,600 characters with only a few dozen to spare, so
# the rule there stays terse; examples and reasons live in the channel block, which has no cap.
base_prompt = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
check(
    'CLAUDE.md: background work is for jobs the user asked for',
    'a ONE-OFF job THE USER ASKED FOR' in base_prompt,
)
check(
    'CLAUDE.md: a plan Naota proposed is not an order',
    'is not an order' in base_prompt and 'never queue it' in base_prompt,
)
check('CLAUDE.md: a planning chat creates zero tasks', 'ZERO tasks' in base_prompt)
check('CLAUDE.md keeps the old ladder (answer directly first)', 'Answer directly' in base_prompt)

print()
if failed_labels:
    print(f'ĐỎ {len(failed_labels)} mục: ' + '; '.join(failed_labels[:4]))
    sys.exit(1)
print('Tất cả xanh.')
