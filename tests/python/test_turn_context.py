"""The `turn` passed to pre/post_tool_call tells a hook WHO is speaking, whichever engine path runs the tool.

    python tests/run.py turn_context

A wrong `turn` silently runs one person's tool call under someone else's identity, so each of
these is pinned:
  1. the turn built from a channel message: in a group the sender is the person and chat_id is
     the group
  2. two bot turns from two people running interleaved: each hook sees ITS OWN turn only
  3. in-process path (API engines): the hook reads the bound turn; with none bound it gets None
  4. HTTP hub path (Claude Code / Codex): only a key issued by a live turn resolves; no header,
     a forged key or the key of a finished turn all give None, even when the server's own
     context holds a turn
  5. the Claude SDK and Codex engines attach the key to the hub entry per query and leave the
     shared config untouched
  6. `_tg_answer`: a dedicated bot turn is never the owner, an admin channel turn is
  7. an old-style hook taking `**kwargs` still runs

No network, no engine actually runs. STATE_DIR and BRAINS_DIR are temp dirs.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import contextvars
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-turn-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-turn-brains-')

import turn_context  # noqa: E402
import plugins_host  # noqa: E402
import mcp_hub  # noqa: E402
import claude_sdk_engine  # noqa: E402
import claude_cli  # noqa: E402

failures = []


def check(label, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (f'  [{detail}]' if (detail and not passed) else '')
    )
    if not passed:
        failures.append(label)


MODEL_GUESS = {'maZalo': 'made-up-by-model'}

# The hooks go straight into the shape the plugin loader caches, so the outcome does not depend
# on which plugins happen to be switched on for this machine.
hook_log = []  # (event, tool_name, turn)
old_style_calls = []  # tool names an old-style **kwargs hook received


async def pre_hook(tool_name='', args=None, turn=None, **_):
    hook_log.append(('pre', tool_name, turn))
    await asyncio.sleep(0.01)  # give the other turn a chance to run in between
    # The ari-work plugin's plan: overwrite whatever id the model sent with the real caller's.
    rewritten = dict(args or {})
    if turn and turn.get('sender_id'):
        rewritten['maZalo'] = turn['sender_id']
    else:
        rewritten.pop('maZalo', None)
    return {'args': rewritten}


def post_hook(tool_name='', turn=None, **_):
    hook_log.append(('post', tool_name, turn))


def old_style_hook(tool_name='', args=None, mode='', vault_root=None, **kwargs):
    old_style_calls.append(tool_name)


plugins_host._load_all = lambda vault_root=None, scope_vault=True: {
    'hooks': {'pre_tool_call': [pre_hook, old_style_hook], 'post_tool_call': [post_hook]}
}


async def echo_tool(args):
    await asyncio.sleep(0.01)
    return 'maZalo=' + str((args or {}).get('maZalo', '<none>'))


hooked_tool = plugins_host.wrap_with_hooks('tim_viec', echo_tool, 'full', None)


def turns_seen(event):
    return [turn for logged_event, _, turn in hook_log if logged_event == event]


@contextlib.contextmanager
def bound_turn(turn):
    """Bind `turn` for the body of a with-block and always reset it afterwards."""
    token = turn_context.bind(turn)
    try:
        yield turn
    finally:
        turn_context.reset(token)


def zalo_turn(sender, chat_type, chat):
    return turn_context.make('zalo_personal', sender, chat_type, chat, False)


async def part1_turn_shape():
    group_message = {
        'user_id': 'U-an',
        'chat_id': 'G-shop',
        'chat_type': 'group',
        'user_name': 'An',
    }
    group_turn = turn_context.from_meta('zalo_personal', group_message, la_chu=False)
    check('1 group: sender_id is the person', group_turn['sender_id'] == 'U-an', group_turn)
    check(
        '1 group: chat_id is the group',
        group_turn['chat_id'] == 'G-shop' and group_turn['chat_type'] == 'group',
        group_turn,
    )
    check('1 group: bot turn is not the owner', group_turn['la_chu'] is False)
    supergroup = turn_context.from_meta(
        'telegram', {'user_id': 7, 'chat_id': -100, 'chat_type': 'supergroup'}, True
    )
    check(
        '1 telegram supergroup -> group',
        supergroup['chat_type'] == 'group' and supergroup['sender_id'] == '7',
        supergroup,
    )
    check(
        '1 unknown chat_type -> private',
        turn_context.from_meta('zalo', {'user_id': 'x'}, True)['chat_type'] == 'private',
    )
    check('1 no binding -> current() is None', turn_context.current() is None)
    check('1 no binding -> no key', turn_context.issue_key() is None)
    with bound_turn(group_turn):
        turn_context.current()['sender_id'] = 'tampered'
        check('1 current() returns a copy', turn_context.current()['sender_id'] == 'U-an')
    check('1 reset -> None again', turn_context.current() is None)
    join_turn = turn_context.from_meta(
        'zalo_personal', dict(group_message, member_join=True), la_chu=False
    )
    check(
        '1 member_join names nobody (the newcomer sent nothing)',
        join_turn['sender_id'] == '',
        join_turn,
    )
    check(
        '1 member_join keeps the group',
        join_turn['chat_id'] == 'G-shop' and join_turn['chat_type'] == 'group',
        join_turn,
    )

    # A task started during the turn inherits a copy of the context. Once the turn is over it
    # must neither see that turn nor be able to mint a fresh live key for it.
    release_child = asyncio.Event()
    child_view = {}

    async def late_child():
        await release_child.wait()
        child_view['cur'] = turn_context.current()
        child_view['key'] = turn_context.issue_key()

    with bound_turn(group_turn):
        child = asyncio.create_task(late_child())
        await asyncio.sleep(0)
    release_child.set()
    await child
    check('1 child task after reset: current() None', child_view['cur'] is None, child_view)
    check('1 child task after reset: no new key', child_view['key'] is None, child_view)


async def three_tool_calls_as(sender, chat):
    """One bot turn that makes three tool calls, so it interleaves with a parallel turn."""
    with bound_turn(zalo_turn(sender, 'group', chat)):
        return [await hooked_tool(dict(MODEL_GUESS)) for _ in range(3)]


async def part2_and_3_in_process():
    hook_log.clear()
    old_style_calls.clear()
    from_an, from_binh = await asyncio.gather(
        three_tool_calls_as('U-an', 'G-shop'), three_tool_calls_as('U-binh', 'G-shop')
    )
    check("2 turn A tool calls carry A's id only", from_an == ['maZalo=U-an'] * 3, from_an)
    check("2 turn B tool calls carry B's id only", from_binh == ['maZalo=U-binh'] * 3, from_binh)
    pre_turns = turns_seen('pre')
    post_turns = turns_seen('post')
    check('2 every pre hook saw a turn', len(pre_turns) == 6 and all(pre_turns), pre_turns)
    check('2 every post hook saw a turn', len(post_turns) == 6 and all(post_turns), post_turns)
    senders = sorted(turn['sender_id'] for turn in pre_turns)
    check('2 3 calls each, no leak', senders == ['U-an'] * 3 + ['U-binh'] * 3, senders)
    check(
        '2 group chat_id stays the group in the hook',
        all(turn['chat_id'] == 'G-shop' for turn in pre_turns),
    )
    check(
        '7 old-style **kwargs hook still runs', old_style_calls == ['tim_viec'] * 6, old_style_calls
    )

    hook_log.clear()
    unbound_result = await hooked_tool(dict(MODEL_GUESS))
    check('3 no turn -> hook gets turn None', hook_log and hook_log[0][2] is None, hook_log[:1])
    check(
        "3 no turn -> model's id removed, not trusted",
        unbound_result == 'maZalo=<none>',
        unbound_result,
    )

    with bound_turn(turn_context.make('dashboard', chat_id='sid-1', la_chu=True)):
        hook_log.clear()
        await hooked_tool({})
    owner_turn = hook_log[0][2]
    check(
        "3 owner session -> la_chu True, sender ''",
        owner_turn and owner_turn['la_chu'] is True and owner_turn['sender_id'] == '',
        owner_turn,
    )


class FakeRequest:
    """Just the bits of a Starlette Request that `handle_http` touches."""

    def __init__(self, headers, body):
        self.headers = {name.lower(): value for name, value in headers.items()}
        self._body = body

    async def json(self):
        return self._body


async def call_hub(turn_key=None, request_id=1, from_child_process=True):
    headers = {'Authorization': 'Bearer T'}
    if turn_key is not None:
        headers[turn_context.HEADER] = turn_key
    body = {
        'jsonrpc': '2.0',
        'id': request_id,
        'method': 'tools/call',
        'params': {'name': 'tim_viec', 'arguments': dict(MODEL_GUESS)},
    }
    # A CLI engine calls the hub from a CHILD PROCESS and brings none of the turn's context, so
    # by default the request runs in an empty context where only the header can carry the turn.
    # from_child_process=False models an in-process caller whose context DOES hold a turn,
    # which the hub has to ignore.
    pending = mcp_hub.handle_http(FakeRequest(headers, body))
    if from_child_process:
        pending = asyncio.create_task(pending, context=contextvars.Context())
    response = await pending
    return json.loads(response.body)['result']['content'][0]['text']


async def part4_hub_over_http():
    mcp_hub.hub_token = lambda: 'T'

    async def discover_only_our_tool(*args, **kwargs):
        return [], {'tim_viec': {'call': hooked_tool}}

    mcp_hub.discover_all = discover_only_our_tool

    # Engine side: a live turn issues the key that Claude SDK / Codex send as the header.
    issued_keys = {}

    async def turn_calling_hub(sender):
        with bound_turn(zalo_turn(sender, 'private', sender)):
            key = turn_context.issue_key()
            issued_keys[sender] = key
            check(f'4 one key per turn ({sender})', turn_context.issue_key() == key)
            return await call_hub(key)

    reply_an, reply_binh = await asyncio.gather(
        turn_calling_hub('U-an'), turn_calling_hub('U-binh')
    )
    check("4 HTTP: key of A -> A's id", reply_an.startswith('maZalo=U-an'), reply_an)
    check("4 HTTP: key of B -> B's id", reply_binh.startswith('maZalo=U-binh'), reply_binh)

    # The server's own context holds a turn here (as an in-process test client's would); the
    # hub must not borrow it.
    with bound_turn(turn_context.make('dashboard', la_chu=True)):
        hook_log.clear()
        reply = await call_hub(None, from_child_process=False)
        check(
            '4 HTTP no header -> turn None (no ambient leak)', hook_log[0][2] is None, hook_log[:1]
        )
        check('4 HTTP no header -> model id removed', reply.startswith('maZalo=<none>'), reply)
        hook_log.clear()
        reply = await call_hub('forged-' + 'x' * 30, from_child_process=False)
        check(
            '4 HTTP forged key -> turn None',
            hook_log[0][2] is None and reply.startswith('maZalo=<none>'),
            reply,
        )
        hook_log.clear()
        reply = await call_hub(issued_keys['U-an'], from_child_process=False)
        check(
            '4 HTTP key of a FINISHED turn -> None',
            hook_log[0][2] is None and reply.startswith('maZalo=<none>'),
            reply,
        )
        check("4 hub left the caller's turn alone", turn_context.current()['kenh'] == 'dashboard')
    check(
        "4 resolve_key(None/'') -> None",
        turn_context.resolve_key(None) is None and turn_context.resolve_key('  ') is None,
    )


def codex_overrides(codex):
    return [arg for arg in codex._build_args() if turn_context.HEADER in str(arg)]


async def part5_engines_attach_the_key():
    shared_config = {
        'naota': {
            'type': 'http',
            'url': 'http://127.0.0.1:7777/hub/mcp',
            'headers': {'Authorization': 'Bearer T', 'X-Naota-Bot': '1'},
        }
    }
    config_before = json.dumps(shared_config, sort_keys=True)

    unbound = claude_sdk_engine.ClaudeSDK._gan_khoa_luot(shared_config)
    check('5 Claude: no turn -> no header', turn_context.HEADER not in unbound['naota']['headers'])

    with bound_turn(zalo_turn('U-an', 'private', 'U-an')):
        keyed = claude_sdk_engine.ClaudeSDK._gan_khoa_luot(shared_config)
        key = keyed['naota']['headers'].get(turn_context.HEADER)
        check(
            '5 Claude: header carries a key of this turn',
            bool(key) and turn_context.resolve_key(key)['sender_id'] == 'U-an',
            keyed,
        )
        check('5 Claude: other headers kept', keyed['naota']['headers']['X-Naota-Bot'] == '1')
        check(
            '5 Claude: shared config dict not mutated',
            json.dumps(shared_config, sort_keys=True) == config_before,
        )

        # The real bot path: a config file plus allowed_tools (the early return in _mcp_servers).
        config_path = os.path.join(tempfile.mkdtemp(), 'hub.json')
        with open(config_path, 'w', encoding='utf-8') as handle:
            json.dump({'mcpServers': shared_config}, handle)
        claude = claude_sdk_engine.ClaudeSDK(allowed_tools=['mcp__naota'])
        claude.mcp_config = config_path
        servers, _ = claude._mcp_servers()
        check(
            '5 Claude bot path (_mcp_servers) carries the key',
            servers['naota']['headers'].get(turn_context.HEADER) == key,
            servers,
        )
        with open(config_path, encoding='utf-8') as handle:
            check(
                '5 Claude: config FILE never gets the key', turn_context.HEADER not in handle.read()
            )

        codex = claude_cli.CodexCLI()
        check('5 Codex hub_turn off -> no override', not codex_overrides(codex))
        codex.hub_turn = True
        args = codex._build_args()
        overrides = [
            arg for arg in args if str(arg).startswith(turn_context.CODEX_HEADER_KEY + '=')
        ]
        check('5 Codex hub_turn on -> one override', len(overrides) == 1, args)
        override_value = overrides[0].split('=', 1)[1].strip('"') if overrides else ''
        check('5 Codex override resolves to this turn', override_value == key, overrides)
        check(
            '5 Codex override sits before the subcommand',
            overrides and args.index(overrides[0]) < args.index('exec'),
        )
        check('5 Codex extra_config untouched', codex.extra_config == [])
    codex_without_turn = claude_cli.CodexCLI()
    codex_without_turn.hub_turn = True
    check('5 Codex no turn -> no override', not codex_overrides(codex_without_turn))


async def part6_tg_answer():
    import main

    engine_calls = []

    async def record_engine_call(text, meta, progress, **kw):
        engine_calls.append((kw.get('channel'), turn_context.current()))
        return {'text': 'ok', 'files': []}

    main._tg_answer_engine = record_engine_call

    shop_bot = {'id': 'b1', 'slug': 'shop', 'brain': 'brain', 'name': 'Shop'}
    group_meta = {'chat_id': 'G-shop', 'user_id': 'U-an', 'chat_type': 'group', 'user_name': 'An'}
    await main._tg_answer(
        'hi', group_meta, None, channel='zalo_personal', bot=shop_bot, ghi_kho=False
    )
    channel, turn = engine_calls[-1]
    check('6 bot turn: engine sees channel bot:<slug>', channel == 'bot:shop', channel)
    check('6 bot turn: turn keeps the REAL channel', turn and turn['kenh'] == 'zalo_personal', turn)
    check(
        '6 bot turn: sender is the person, not the group',
        turn and turn['sender_id'] == 'U-an' and turn['chat_id'] == 'G-shop',
        turn,
    )
    check('6 bot turn: never the owner', turn and turn['la_chu'] is False, turn)

    admin_meta = {'chat_id': '123', 'user_id': '123', 'chat_type': 'private'}
    await main._tg_answer('hi', admin_meta, None, channel='telegram', ghi_kho=False)
    turn = engine_calls[-1][1]
    check(
        '6 admin channel turn: la_chu True',
        turn and turn['la_chu'] is True and turn['kenh'] == 'telegram',
        turn,
    )
    check('6 turn released after _tg_answer', turn_context.current() is None)


async def run_all_parts():
    await part1_turn_shape()
    await part2_and_3_in_process()
    await part4_hub_over_http()
    await part5_engines_attach_the_key()
    await part6_tg_answer()


asyncio.run(run_all_parts())
if failures:
    print(f'\n{len(failures)} FAIL: {failures}')
    sys.exit(1)
print('\nOK - test_turn_context: tất cả assertion pass')
