"""When Naota falls back to another model, the chat shows the one that REALLY answers.

    python tests/run.py route_fallback_chip      (no network, no real CLI)

From a customer report: Antigravity hit its quota, Naota moved on to ChatGPT and then Claude Code,
yet the model chip under the chat kept saying "Gemini 3.8 Flash" with a green dot. The server now
reports, per chat, both what the owner picked and where the turn actually runs (`_route_view`):
in `/sessions/{id}/meta`, in `/chat/route` for a chat with no turns yet, and in a "route" frame at
the start of each turn. No saved setting changes, so the picked model returns once its quota does.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-routechip-')

import config as cfgmod  # noqa: E402
import main  # noqa: E402

fails = []


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


ANTIGRAVITY = 'antigravity-cli'
CHATGPT = 'openai-oauth'
CLAUDE = 'anthropic-cli'


def three_plans():
    """Usage order Antigravity (MAIN), then ChatGPT, then Claude Code; all three signed in."""
    return {
        'order': [ANTIGRAVITY, CHATGPT, CLAUDE],
        'main': {'provider': ANTIGRAVITY, 'model': 'gemini-3.8-flash'},
        'profiles': {
            ANTIGRAVITY: {'model': 'gemini-3.8-flash', 'reasoning': 'off'},
            CHATGPT: {'model': 'gpt-5.5', 'reasoning': 'off'},
            CLAUDE: {'model': 'opus', 'reasoning': 'high'},
        },
    }


def rest_until(provider, until):
    main._PIN_LIMITED[provider] = until


def picked_antigravity(view):
    return view['selected_provider'] == ANTIGRAVITY and view['selected_model'] == 'gemini-3.8-flash'


real_connected = main._routing_connected_ids
main._routing_connected_ids = lambda _s: [ANTIGRAVITY, CHATGPT, CLAUDE]
main._PIN_LIMITED.clear()
try:
    model_cfg = three_plans()

    # Case 1: no quota trouble, the picked model runs and nothing falls back.
    view = main._route_view(model_cfg, {})
    check(
        'all fine: runs on the picked card',
        view['provider'] == ANTIGRAVITY and view['fallback'] is False,
        view,
    )
    check('all fine: the picked model is MAIN', picked_antigravity(view))
    check(
        'all fine: no card resting, no notice',
        view['limited'] == {} and 'content' not in view,
        view,
    )
    check("all fine: the Effort is the picked card's", view['reasoning'] == 'off', view)

    # Case 2, the customer's: Antigravity and then ChatGPT out of quota, Claude Code answers.
    now = time.time()
    rest_until(ANTIGRAVITY, now + 3600)
    rest_until(CHATGPT, now + 600)
    view = main._route_view(model_cfg, {})
    check(
        'both out: Claude Code runs',
        view['provider'] == CLAUDE and view['model'] == 'opus',
        view,
    )
    check(
        'both out: flagged as a quota fallback, with the reset time',
        view['fallback'] is True
        and view['reason'] == 'quota'
        and abs(view['until'] - (now + 3600)) < 2,
        view,
    )
    check("both out: the picked model is still Antigravity's", picked_antigravity(view))
    check(
        'both out: every resting card is listed',
        set(view['limited']) == {ANTIGRAVITY, CHATGPT},
        view['limited'],
    )
    notice = view.get('content') or ''
    check(
        'the notice says who ran out and who answers',
        'Antigravity' in notice and 'Claude Code' in notice,
        notice,
    )
    check('the notice has no long dash', '\u2014' not in notice and '\u2013' not in notice, notice)
    check(
        'names for the chip',
        view['name'] == 'Claude Code' and view['selected_name'] == 'Antigravity',
        view,
    )
    check(
        "the fallback card's Effort comes along (the chip follows it)",
        view['reasoning'] == 'high',
        view,
    )

    # Case 3: a chat pinned to ChatGPT, where the pin itself is the pick.
    view = main._route_view(model_cfg, {'pinned_provider': CHATGPT, 'pinned_model': 'gpt-5.5'})
    check(
        'pinned chat: the pin is what was picked',
        view['selected_provider'] == CHATGPT and view['selected_model'] == 'gpt-5.5',
        view,
    )
    check(
        'pinned chat out of quota: a fallback card runs and is flagged',
        view['fallback'] is True and view['provider'] == CLAUDE and view['reason'] == 'quota',
        view,
    )

    # Case 4: a turn run_turn already rerouted; the view reports that route.
    view = main._route_view(model_cfg, {}, (CHATGPT, 'oauth', '', 'gpt-5.5'))
    check(
        'given route: reported as it is',
        view['provider'] == CHATGPT and view['model'] == 'gpt-5.5' and view['fallback'],
    )

    # Case 5: quota is back, the picked model runs again by itself and no saved value changed.
    main._PIN_LIMITED.clear()
    view = main._route_view(model_cfg, {})
    check(
        'quota back: on the picked card again, no fallback',
        view['provider'] == ANTIGRAVITY and view['fallback'] is False and view['limited'] == {},
        view,
    )
    check('no saved value changed', model_cfg == three_plans())

    # Case 6: a picked card that cannot run for some other reason.
    main._PIN_LIMITED.clear()
    view = main._route_view(model_cfg, {'pinned_provider': 'groq', 'pinned_model': 'llama-4'})
    check(
        'pin on a card with no key: flagged as unavailable, not quota',
        view['fallback'] is True and view['reason'] == 'unavailable' and view['until'] == 0,
        view,
    )

    # Case 7: the HTTP endpoints.
    cfgmod.update_settings({'model': three_plans()})
    rest_until(ANTIGRAVITY, time.time() + 3600)
    rest_until(CHATGPT, time.time() + 3600)
    empty_chat = asyncio.run(main.chat_route())
    check(
        '/chat/route: a chat with no turns learns where its first turn runs',
        empty_chat.get('provider') == CLAUDE and empty_chat.get('fallback') is True,
        empty_chat,
    )
    main.get_store().get_or_create('phien-route', brain='brain', engine='cli', model=None)
    meta = main._sessions_meta_sync('phien-route')
    route = meta.get('route') if isinstance(meta, dict) else None
    check(
        '/sessions/{id}/meta carries the route',
        bool(route) and route.get('provider') == CLAUDE and route.get('fallback') is True,
        route if isinstance(meta, dict) else meta,
    )
    main._PIN_LIMITED.clear()
finally:
    main._routing_connected_ids = real_connected
    main._PIN_LIMITED.clear()

# Case 8: the wiring in main.py.
main_source = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
start = main_source.index('class _TurnFrames:')
turn_frames = main_source[start : main_source.index('        async def run_turn(')]
route_at = turn_frames.find('"type": "route"')
check(
    'every turn sends a route frame',
    route_at > 0
    and '_route_view(t.mcfg, t.row, (t.prov, t.kind, t.api_key, t.api_model))' in turn_frames,
)
check(
    'the route frame comes before the first status line',
    0 < route_at < turn_frames.find('"type": "status"'),
)
check('a rerouted turn says so in its frame', '"rerouted": bool(t.route)' in turn_frames)
check('the endpoint for a chat with no turns exists', '@app.get("/chat/route")' in main_source)

print()
if fails:
    print(f'ĐỎ {len(fails)} mục')
    raise SystemExit(1)
print('Tất cả xanh.')
