"""Queuing Kanban work must work from EVERY brain, not only the two engines that run shell commands.

Run with: python tests/run.py giao_viec_moi_engine

A real bug, found while checking whether the API engines could act the way Claude Code and Codex do.

`CLAUDE.md` and `docs/10-models-va-engine.md` both promise every brain the same toolkit, "queue
Kanban work" included, with the ONLY difference being whether shell commands run. That promise was
false: the only way to queue work was `POST /kanban/task`, and calling it needs Bash and curl, so
only Claude Code and Codex could. Five API engines were left out.

Worse than the gap: `CLAUDE.md` also tells Naota "never say you cannot do tasks, that is untrue".
So an API engine would CONFIDENTLY accept the job and then silently do nothing. The user waits for
work that never runs, with no error line anywhere.

The user chose to fix the CODE rather than lower the documentation. This file keeps that fix
standing, ordered by risk:

1. **The tool must reach the API engine.** That is the whole reason the feature exists. The real
   path runs through the MCP Hub, and with lazy mode on it sits behind
   `naota_search_tools`/`naota_run_tool`, so the test must take that path, not call the function.
2. **The default permission level is `full`** (changed when the user dropped the rule "never queue
   money/orders/posting/customer messages automatically"). The tool used to refuse full outright and
   default to `suggest`; now it acts outward as chat does, and an unknown mode clamps to full instead
   of drifting.
3. **Gaps that send work into the void must not be swallowed**: the wrong brain, a lost recipient.
4. **The docs must match the code.** That was the original bug, so it gets canaries of its own.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import pathlib
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-viec-')

import mcp_hub  # noqa: E402
import plugins_host  # noqa: E402
import tasks as tasks_mod  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


VAULT = pathlib.Path(tempfile.mkdtemp(prefix='naota-vault-'))
(VAULT / 'Naota').mkdir(parents=True, exist_ok=True)
REPLY_TO = 'web:phien123'


# Part 0: the plugin loads and declares itself correctly.
plugin = {entry.get('slug'): entry for entry in plugins_host.describe(None)}.get('naota-task') or {}
check('the naota-task plugin exists', bool(plugin))
check('the plugin loads without error', not plugin.get('error'))
check(
    'the plugin is on by default (off would still break the promise)', plugin.get('enabled') is True
)
check('it ships with the app, not as a user-installed copy', plugin.get('source') == 'bundled')
check('it declares the right tool', plugin.get('tools') == ['naota_task'])
# min_mode is declared in two places: the manifest (what the Plugins page SHOWS the user) and
# register_tool (what is actually ENFORCED). The gate only reads the second. If they diverge, the
# Plugins page lies about its own permissions: the user reads "read only" and relaxes while the tool
# can still write.
plugin_source = (ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py').read_text(
    encoding='utf-8'
)
check(
    'CANARY: the min_mode shown matches the min_mode really enforced',
    plugin.get('min_mode') == 'safe' and 'min_mode="safe"' in plugin_source,
)


def all_tasks(feature):
    columns = feature.board_view(str(VAULT)).get('columns') or {}
    return [task for column in columns.values() for task in column]


async def tool_caller(mode, vault_root):
    """The naota_task call as an API engine reaches it through the hub, lazy mode or not."""
    tools, routes = await mcp_hub.discover_all(mode, vault_root=vault_root)
    if 'naota_search_tools' in [tool.get('fn') for tool in tools]:
        run_tool = routes['naota_run_tool']['call']

        async def call(args):
            return await run_tool({'name': 'naota_task', 'args': args})

        return call
    return (routes.get('naota_task') or {}).get('call')


async def scenario():
    # Part 1: the tool reaches an API engine through the REAL hub path.
    tools, routes = await mcp_hub.discover_all('full', vault_root=str(VAULT))
    names = [tool.get('fn') or tool.get('name') for tool in tools]

    if 'naota_search_tools' in names:
        # Lazy mode on: everything outside the core group hides behind the meta-tools. That is the
        # REAL path of an API engine once many sources are connected, so test it rather than
        # calling the function directly.
        found = await routes['naota_search_tools']['call']({'query': 'giao việc chạy nền kanban'})
        check('CANARY: an API engine can find the queue-work tool', 'naota_task' in found)
        run_tool = routes['naota_run_tool']['call']

        async def queue(args):
            return await run_tool({'name': 'naota_task', 'args': args})
    else:
        check('CANARY: an API engine sees the queue-work tool', 'naota_task' in names)
        direct = (routes.get('naota_task') or {}).get('call')

        async def queue(args):
            return await direct(args)

    # Part 2: no queue yet must be reported plainly. Checked BEFORE the queue is built.
    # A queue not built yet (the server still starting) must give a clear message rather than a
    # traceback: a tool call blowing up mid-turn shows the engine a stack trace instead of a reason.
    reply = await queue({'op': 'list'})
    check(
        'no queue yet is reported clearly, without blowing up',
        'ERROR' in reply and 'hàng đợi' in reply,
    )

    # With a real title: if an unknown op were treated as `add` it would SUCCEED instead of failing,
    # and a test that only looked for "ERROR" on a call without a title would stay green while the
    # tool queued work for every op it did not understand.
    reply = await queue({'op': 'xoa-sach-moi-thu', 'title': 'việc lọt cửa'})
    check(
        'CANARY: an unknown op is refused, NOT taken as queuing work',
        'ERROR' in reply and 'op phải là' in reply,
    )

    # Part 3: build the real queue and queue real work.
    from fastapi import FastAPI

    deps = tasks_mod.TasksDeps(
        brain_root=lambda brain: brain if os.path.isdir(brain) else str(VAULT),
        atomic_write_text=lambda path, text: pathlib.Path(path).write_text(text, encoding='utf-8'),
        execute_workflow=None,
        workflows_dir=lambda brain: str(VAULT / 'Naota' / 'workflows'),
        build_system_prompt=lambda *args, **kwargs: '',
        aux_model=lambda *args, **kwargs: ('', ''),
        aux_swap=None,
        safe_tools=[],
        state_dir=pathlib.Path(os.environ['NAOTA_STATE_DIR']),
        scheduler_brains=lambda: [str(VAULT)],
        apply_mcp=None,
        mcp_allow_patterns=lambda *args, **kwargs: [],
        report=None,
    )
    feature = tasks_mod.register(FastAPI(), deps)
    check('tasks.current() returns the running queue', tasks_mod.current() is feature)

    reply = await queue({'op': 'add', 'title': 'soạn báo cáo tuần', 'chat_id': REPLY_TO})
    check('work can be queued', 'Đã giao việc' in reply)
    check('a job id comes back for follow-up', 'Mã việc:' in reply)
    check('CANARY: the default is full (Naota acts itself; the old rule is gone)', 'full' in reply)
    first_reply = reply

    # An explicit full is accepted too, no longer refused as before.
    full_reply = await queue(
        {'op': 'add', 'title': 'chạy quảng cáo hộ anh', 'mode': 'full', 'chat_id': REPLY_TO}
    )
    check(
        'mode=full is accepted, no ERROR any more',
        'Đã giao việc' in full_reply and 'full' in full_reply,
    )

    # Say plainly that this answer does NOT wait for the job to finish. A CLAUDE.md rule, and the
    # number one misunderstanding of users queuing work for the first time.
    #
    # The wording DEPENDS on the orchestration level, which is the truth: a new brain defaults to
    # `orchestration="off"`, so no dispatcher picks the work up. Saying "running in the background,
    # the result comes back on its own" in that state promises something that will not happen, and the
    # model passes it on word for word: the "queued it, nothing happened, never ran" bug.
    check(
        'CANARY: with orchestration OFF it must NOT promise the job is running',
        'KHÔNG tự chạy' in first_reply and 'chạy nền' not in first_reply,
    )
    check('it also tells the user how to turn it on', 'AI tự vận hành' in first_reply)

    # Part 4: gaps are not swallowed.
    reply = await queue({'op': 'add', 'title': 'việc mồ côi'})
    check('CANARY: a missing recipient is a WARNING, not swallowed', 'CẢNH BÁO' in reply)
    check('the warning spells out the consequence', 'mất hút' in reply)

    reply = await queue({'op': 'add'})
    check('a missing title is refused', 'ERROR' in reply)

    # An unknown mode (a typo, or a made-up level name) must CLAMP to the default (full), not be left
    # for enqueue to turn into "auto", a level nobody chose.
    reply = await queue(
        {'op': 'add', 'title': 'việc mode lạ', 'mode': 'sieu-cap', 'chat_id': REPLY_TO}
    )
    check(
        'CANARY: an unknown mode clamps to full (the default), it does not drift to auto',
        'Đã giao việc' in reply and 'Mức quyền: full' in reply,
    )

    # Lowering the level explicitly still works: for a read-only job the model passes suggest.
    reply = await queue(
        {'op': 'add', 'title': 'chỉ đọc rồi đề xuất', 'mode': 'suggest', 'chat_id': REPLY_TO}
    )
    check(
        'mode=suggest lowers it to read only',
        'Đã giao việc' in reply and 'Mức quyền: suggest' in reply,
    )

    # Part 5: the work REALLY sits in the store, with the right attributes.
    reply = await queue({'op': 'list'})
    check('the list shows the work just queued', 'soạn báo cáo tuần' in reply)

    queued = all_tasks(feature)
    check('the work is really in the store, not just printed', len(queued) == 5)
    modes = sorted(task.get('execution_mode') for task in queued)
    check(
        'CANARY: execution_mode stores the level given (4 full, 1 suggest): ' + ','.join(modes),
        modes == ['full', 'full', 'full', 'full', 'suggest'],
    )
    check(
        'CANARY: chat_id is stored so the result reaches the right person',
        any(task.get('chat_id') == REPLY_TO for task in queued),
    )
    check(
        'the work is recorded as created by chat',
        all(task.get('created_by') == 'chat' for task in queued),
    )

    # Part 6: two barriers depend on CONTEXT and must be tried in that context.
    # Suggest mode (read only): queuing work is a write, so it must be blocked at the PERMISSION LAYER,
    # not left to the tool's good manners. That is why the plugin declares min_mode=safe.
    read_only_call = await tool_caller('suggest', str(VAULT))
    reply = await read_only_call({'op': 'add', 'title': 'lén giao việc'})
    check(
        'CANARY: read-only mode BLOCKS queuing work at the permission layer',
        'ERROR' in reply and 'quyền' in reply,
    )
    check('the store count is unchanged after the blocked attempt', len(all_tasks(feature)) == 5)

    # With no known brain it MUST refuse rather than quietly fall back to Brain Default: work queued
    # on the wrong brain runs on someone else's data. (The very bug image_gen once had.)
    no_brain_tools, no_brain_routes = await mcp_hub.discover_all('full', vault_root=None)
    if 'naota_search_tools' in [tool.get('fn') for tool in no_brain_tools]:
        reply = await no_brain_routes['naota_run_tool']['call'](
            {'name': 'naota_task', 'args': {'op': 'add', 'title': 'việc lạc brain'}}
        )
        check(
            'CANARY: no known brain means REFUSE, never fall back to the default brain',
            'ERROR' in reply and 'brain' in reply,
        )
        check('the stray work lands in no store', len(all_tasks(feature)) == 5)

    # Part 6b: the other side of the orchestration gate. LAST, since it adds one more job to the store.
    # Once "AI tự vận hành" is on, "running in the background, the result comes back" is the truth, and
    # the tool must say so. Checking both directions proves the gate READS the orchestration level
    # instead of pasting a fixed line (the earlier version did, and so was wrong at off all along).
    feature.store.set_orchestration(str(VAULT), 'auto')
    reply = await queue({'op': 'add', 'title': 'việc khi đã bật điều phối', 'chat_id': REPLY_TO})
    check(
        'only with AI tự vận hành on does it say the work runs in the background',
        'chạy nền' in reply,
    )
    feature.store.set_orchestration(str(VAULT), 'off')

    # Same for the warning on op=list. The gate used to read `not view.get("orchestration")`, but the
    # value is the STRING "off", always truthy, so that warning had never been printed once.
    check(
        'CANARY: op=list warns while orchestration is off',
        'KHÔNG tự chạy' in await queue({'op': 'list'}),
    )

    # Part 6c: cancelling from chat, through the same hub path.
    reply = await queue({'op': 'add', 'title': 'job to cancel from chat', 'chat_id': REPLY_TO})
    task_id = reply.split('Mã việc: ', 1)[-1].split('\n', 1)[0].strip()
    reply = await queue({'op': 'cancel', 'id': task_id, 'reason': 'owner changed plans'})
    check(
        'op=cancel through the hub cancels a queued job',
        reply.startswith('Đã huỷ việc ' + task_id)
        and feature.store.get_task(task_id)['status'] == 'cancelled',
    )
    reply = await queue({'op': 'cancel', 'id': 'no-such-job'})
    check(
        'op=cancel with an unknown id is a clear error', 'ERROR' in reply and 'no-such-job' in reply
    )


asyncio.run(scenario())


# Part 7: all THREE tool-loading paths, not only the API engine one.
# "Every brain" means three different paths, not one:
#   - API engines -> mcp_hub.discover_all() in-process   (covered by part 1 above)
#   - Codex       -> the hub over HTTP, with an X-Naota-Vault header
#   - Claude Code -> plugins_host.plugin_tools() loaded STRAIGHT into the SDK, NOT through the hub
# The Claude path is separate (it sends X-Naota-No-Plugins so the hub drops the plugin group, then
# loads them in-process), so a change breaking exactly that path would slip past part 1.
claude_tools, claude_routes = plugins_host.plugin_tools('full', str(VAULT), scope_vault=False)
check(
    'CANARY: the Claude Code path has the queue-work tool too',
    'naota_task' in [tool['fn'] for tool in claude_tools],
)
claude_reply = asyncio.run(
    claude_routes['naota_task']['call'](
        {'op': 'add', 'title': 'chạy quảng cáo', 'mode': 'full', 'chat_id': 'web:x'}
    )
)
check('full level can queue work on that path as well', 'Đã giao việc' in claude_reply)

# Read-only mode must block on this path too: min_mode sits in the route of plugin_tools(mode).
_read_only_tools, read_only_routes = plugins_host.plugin_tools(
    'suggest', str(VAULT), scope_vault=False
)
if 'naota_task' in read_only_routes:
    check(
        'CANARY: the Claude Code path also blocks queuing work in read-only mode',
        'ERROR'
        in asyncio.run(read_only_routes['naota_task']['call']({'op': 'add', 'title': 'lén'})),
    )
else:
    check('in read-only mode the queue-work tool does not appear on the Claude Code path', True)


# Part 8: the docs match the code.
# This was the ORIGINAL bug: the docs promised something the code could not do, for several releases.
# Now that the code can, the canaries face the other way: they keep the docs from claiming LESS than
# reality, and keep "the only difference is Bash" from coming back, since it is still false:
# WebFetch/WebSearch/Task also belong to the two CLI engines alone.
claude_md = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
engines_doc = (ROOT / 'docs' / '10-models-va-engine.md').read_text(encoding='utf-8')

check(
    'CLAUDE.md still promises every brain can queue Kanban work', 'queue Kanban work' in claude_md
)
check(
    'CANARY: CLAUDE.md no longer says the ONLY difference is shell commands',
    'Khác biệt DUY NHẤT' not in claude_md,
)
check(
    'CANARY: CLAUDE.md lists WebFetch/WebSearch as belonging to the CLI engines',
    'WebFetch' in claude_md,
)
check(
    'CANARY: docs/10 no longer says the only difference is running shell commands',
    'Khác biệt **duy nhất** là chạy được lệnh máy hay không' not in engines_doc,
)
check('docs/10 mentions the queue-work tool for API engines', 'naota_task' in engines_doc)

print()
if failed_checks:
    print(f'THẤT BẠI {len(failed_checks)}: {failed_checks}')
    raise SystemExit(1)
print('OK - test_giao_viec_moi_engine: tất cả pass')
