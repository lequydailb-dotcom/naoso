"""When a provider locks a plan account, the whole card pauses instead of rotating to the next.

    python tests/run.py plan_ban     (no network, no real CLI)

Providers sometimes lock a plan account; Google, for Antigravity, says "This service has been
disabled in this account for violation of Terms of Service". Naota used to treat that as just
another 403: the account rested six hours and the very same job went straight to the card's
next Google account. The owner wants rotation kept on subscription plans, but Naota must not
make a fresh lock worse.

What is held here:
  1. the detector (`plan_ban.is_ban_error`) matches the provider's sentence in an engine's own
     error only: not a quota or sign-in refusal, not an MCP line, and never an ANSWER, so a
     customer talking to a bot can never pause the owner's card;
  2. the record survives a restart, notifies once per card, and is lifted when the owner turns
     the account off, removes it, or picks the card again;
  3. plan_accounts: a paused card has no usable account, a caller that runs it anyway gets the
     LOCKED account and never a healthy one, the Models page flags the locked account, and
     account folders are readable by the owner alone;
  4. background work never runs another account of the locked card but still runs the next card;
  5. chat, bots, workflow steps and team turns see the card as unable to run, the refusal is
     named for what it is, Naota Gate (an outside AI) cannot lift the pause, and the ChatGPT
     chatbot path stops rotating on a lock;
  6. the ChatGPT paths that call the plan's HTTP door directly (owner text-only turns and image
     look-ups through bot_oauth_rotation, dictation, image vision, image generation, ChatGPT
     Live) pause the card on a lock, and while paused they refuse without calling any account.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import contextlib
import json
import os
import stat
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-plan-ban-')

import config as cfgmod  # noqa: E402
import model_routing  # noqa: E402
import plan_accounts  # noqa: E402
import plan_ban  # noqa: E402
import aux_engine  # noqa: E402
import bot_oauth_rotation  # noqa: E402
import inbox  # noqa: E402
import main  # noqa: E402
import openai_oauth  # noqa: E402
import turn_context  # noqa: E402

failures = []
AGY = 'antigravity-cli'
GPT = 'openai-oauth'
BAN = (
    'This service has been disabled in this account for violation of Terms of Service. '
    'Please submit an appeal to continue using this product.'
)
LIMIT = "You've hit your usage limit. Upgrade to Pro or try again later."
LOST = 'Not logged in · Please run /login'


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


@contextlib.contextmanager
def patched(target, **replacements):
    """Swap attributes of `target` for the duration of the block, then put them back."""
    saved = {name: getattr(target, name) for name in replacements}
    for name, value in replacements.items():
        setattr(target, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(target, name, value)


notices = []


def record_notice(text, **fields):
    notices.append((text, fields))
    return {}


inbox.add = record_notice


def reset():
    for provider in (AGY, GPT, aux_engine.CLAUDE):
        plan_ban.clear(provider)
    notices.clear()
    aux_engine._COOLDOWN.clear()


def sign_in(provider, account):
    folder = plan_accounts.home(provider, account)
    (folder / 'auth.json').write_text(json.dumps({'tokens': {'access_token': 'x'}}), 'utf-8')
    return folder


def usable_ids(models, provider):
    return [account['id'] for account in plan_accounts.usable(models, provider)]


def main_source():
    return (Path(SERVER) / 'main.py').read_text(encoding='utf-8')


# ---- 1. the detector -----------------------------------------------------------------------
is_ban = plan_ban.is_ban_error
check("Google's lock sentence is detected", is_ban(BAN))
check(
    'it is still detected inside a longer engine error',
    is_ban('agy exited with code 1\nError 403: ' + BAN),
)
check('a quota refusal is not a lock', not is_ban(LIMIT))
check('a lost sign-in is not a lock', not is_ban(LOST))
check(
    "a line from an MCP server never counts as the plan's",
    not is_ban('mcp server gmail: account_deactivated'),
)
check("OpenAI's error code counts as an engine error", is_ban('Error: account_deactivated'))
check(
    "OpenAI's sentence, as engine.ev_loi_http formats it, is detected",
    is_ban('ChatGPT 403: Your OpenAI account has been deactivated, please check your email.'),
)
check('empty text is never a lock', not is_ban('') and not is_ban(None))

# ---- 2. the record -------------------------------------------------------------------------
reset()
check('a card begins unpaused', not plan_ban.paused(AGY))
check('the first lock pauses it', plan_ban.trip(AGY, 'a2', BAN) is True and plan_ban.paused(AGY))
first_fields = notices[0][1] if notices else {}
check(
    'the owner gets one notice that says what to do',
    len(notices) == 1
    and 'a2' in first_fields.get('dedup', '')
    and first_fields.get('kind') == 'system',
)
check(
    'the same lock again changes nothing',
    plan_ban.trip(AGY, 'a2', BAN) is False and len(notices) == 1,
)
check(
    'a second locked account is stored with no second notice',
    plan_ban.trip(AGY, 'main', BAN) is False
    and set(plan_ban.locked(AGY)) == {'a2', 'main'}
    and len(notices) == 1,
)
check('a different card stays unpaused', not plan_ban.paused(GPT))
notices.clear()
plan_ban.trip(GPT, 'main', BAN)
single_card_notice = notices[0][0] if notices else ''
check(
    'on a one-account card the notice does not point to a list the page never shows',
    ('chọn lại thẻ' in single_card_notice or 'choose the card' in single_card_notice)
    and 'danh sách' not in single_card_notice
    and 'account list' not in single_card_notice,
)
plan_ban.clear(GPT)
notices.clear()
plan_ban._cache.update(key=None, data={})
check('the pause survives a restart', plan_ban.paused(AGY))
stored = json.loads(plan_ban._path().read_text(encoding='utf-8'))
check(
    "the file keeps nothing beyond the provider's sentence",
    stored[AGY]['a2']['text'].startswith('This service'),
)
check(
    'forgetting one of the two locked accounts keeps the pause',
    plan_ban.forget(AGY, ['a2']) and plan_ban.paused(AGY),
)
check(
    'forgetting the last one lifts it', plan_ban.forget(AGY, ['main']) and not plan_ban.paused(AGY)
)
plan_ban.trip(AGY, 'a2', BAN)
check(
    'picking the card again lifts all its locks', plan_ban.clear(AGY) and not plan_ban.paused(AGY)
)
check('clearing a card that has no lock reports False', plan_ban.clear(AGY) is False)

# ---- 3. plan_accounts ----------------------------------------------------------------------
reset()
models = {}
plan_accounts.add(models, GPT, 'a2', 'Plus 2')
sign_in(GPT, 'a2')
check('both accounts are usable', usable_ids(models, GPT) == ['main', 'a2'])
plan_ban.trip(GPT, 'a2', BAN, tell=False)
check(
    'a paused card offers no usable account',
    plan_accounts.usable(models, GPT) == [] and plan_accounts.pick(models, GPT) is None,
)
check(
    'a caller that runs it anyway lands on the locked account, never a healthy one',
    (plan_accounts.fallback(models, GPT) or {}).get('id') == 'a2'
    and plan_accounts.current(models, GPT) == 'a2'
    and plan_accounts.run_env(models, GPT)[0] == 'a2',
)
page_rows = {row['id']: row for row in plan_accounts.view(models, GPT)}
check(
    'the Models page flags the locked account',
    page_rows['a2']['locked'] is True and page_rows['main']['locked'] is False,
)
plan_accounts.save(models, GPT, [{'id': 'main'}, {'id': 'a2', 'enabled': False}])
check('switching the locked account off lifts the pause', not plan_ban.paused(GPT))
check('and the other accounts are usable again', usable_ids(models, GPT) == ['main'])
plan_accounts.save(models, GPT, [{'id': 'main'}, {'id': 'a2', 'enabled': True}])
plan_ban.trip(GPT, 'a2', BAN, tell=False)
plan_accounts.save(models, GPT, [{'id': 'main'}], removed=['a2'])
check('removing the locked account lifts the pause as well', not plan_ban.paused(GPT))
# a2 was just removed; add it back and sign it in once more.
plan_accounts.add(models, GPT, 'a2', 'Plus 2')
sign_in(GPT, 'a2')
plan_ban.trip(GPT, 'a2', BAN, tell=False)
plan_accounts.save(models, GPT, [{'id': 'a2', 'enabled': True}, {'id': 'main', 'label': 'renamed'}])
check(
    'renaming or reordering leaves the pause in place',
    plan_ban.paused(GPT) and plan_accounts.current(models, GPT) == 'a2',
)
plan_ban.clear(GPT)
if os.name != 'nt':
    third = plan_accounts.home(GPT, 'a3')
    permissions = [
        stat.S_IMODE(path.stat().st_mode) for path in (third, third.parent, plan_accounts.root())
    ]
    check(
        'account login folders are readable by the owner alone',
        permissions == [0o700] * 3,
        oct(permissions[0]),
    )
    os.chmod(third, 0o755)
    plan_accounts.home(GPT, 'a3')
    check(
        'an older folder is tightened on its next use', stat.S_IMODE(third.stat().st_mode) == 0o700
    )


# ---- 4. background work ----------------------------------------------------------------------
class FakeLink:
    """One engine in a background chain: replays `events` and counts how often it ran."""

    def __init__(self, provider, account='', events=None, plan=True):
        if plan:
            self.account_provider = provider
            self.account_id = account
        else:
            self.provider = provider
        self.model = 'm'
        self.events = events or []
        self.ran = 0

    def is_available(self):
        return True

    def reset_session(self):
        pass

    async def query(self, prompt):
        self.ran += 1
        for event in self.events:
            yield event


def drain(engine):
    async def collect():
        return [event async for event in engine.query('job')]

    return asyncio.run(collect())


def run_chain(*links):
    return drain(aux_engine._FallbackChain(list(links)))


def api_link(events):
    return FakeLink('openrouter', events=events, plan=False)


FINAL = {'type': 'final', 'content': 'done'}


def error_event(text):
    return {'type': 'error', 'content': text}


reset()
locked_main = FakeLink(AGY, 'main', [error_event(BAN)])
healthy_a2 = FakeLink(AGY, 'a2', [FINAL])
next_card = api_link([FINAL])
events = run_chain(locked_main, healthy_a2, next_card)
check(
    "a lock never pushes the job to the card's next Google account",
    (locked_main.ran, healthy_a2.ran) == (1, 0),
)
check(
    'the next card still finishes the job',
    next_card.ran == 1 and events[-1].get('content') == 'done',
)
check('the card is paused and the owner told once', plan_ban.paused(AGY) and len(notices) == 1)
later = (FakeLink(AGY, 'main', [FINAL]), FakeLink(AGY, 'a2', [FINAL]), api_link([FINAL]))
run_chain(*later)
check(
    'later jobs skip every account of the paused card',
    tuple(link.ran for link in later) == (0, 0, 1),
)

reset()
quoting = FakeLink(AGY, 'main', [{'type': 'final', 'content': BAN}])
run_chain(quoting, FakeLink(AGY, 'a2', [FINAL]))
check(
    'a background answer quoting the sentence (an email, a web page) never pauses the card',
    not plan_ban.paused(AGY) and quoting.ran == 1,
)
fake_signout = FakeLink(
    AGY, 'main', [{'type': 'final', 'content': 'Not logged in · Please run /login. ' + BAN}]
)
after_signout = FakeLink(AGY, 'a2', [FINAL])
run_chain(fake_signout, after_signout)
check(
    'nor does an answer that merely looks like a sign-in failure',
    not plan_ban.paused(AGY) and after_signout.ran == 1,
)

reset()
failed_final = FakeLink(AGY, 'main', [{'type': 'final', 'is_error': True, 'content': BAN}])
behind_failed = FakeLink(AGY, 'a2', [FINAL])
run_chain(failed_final, behind_failed)
check(
    "a failed final with the provider's sentence does pause the card",
    plan_ban.paused(AGY) and behind_failed.ran == 0,
)

reset()
out_of_quota = FakeLink(AGY, 'main', [error_event('429 RESOURCE_EXHAUSTED quota')])
quota_next = FakeLink(AGY, 'a2', [FINAL])
run_chain(out_of_quota, quota_next)
check(
    'running out of quota still rotates to the next account, as before',
    quota_next.ran == 1 and not plan_ban.paused(AGY),
)


def refused_without_running(engine, link, events):
    return (
        isinstance(engine, aux_engine._FallbackChain)
        and link.ran == 0
        and events
        and events[-1].get('type') == 'error'
    )


single = FakeLink(AGY, 'a2', [FINAL])
plan_ban.trip(AGY, 'a2', BAN, tell=False)
engine = aux_engine._chain_of([single])
events = drain(engine)
check(
    'a lone background link on a paused card is refused here, never sent to the locked account',
    refused_without_running(engine, single, events),
)
reset()
check('a lone link on an unpaused card is returned as is', aux_engine._chain_of([single]) is single)
claude_link = FakeLink(aux_engine.CLAUDE, 'main', [FINAL])
check(
    'a text-only turn on an unpaused card still gets its lone link back',
    aux_engine.strip_tools(claude_link, claude_link) is claude_link,
)
plan_ban.trip(aux_engine.CLAUDE, 'main', BAN, tell=False)
engine = aux_engine.strip_tools(aux_engine._chain_of([claude_link]), claude_link)
events = drain(engine)
check(
    'a text-only turn (group judge, next-prompt hint) keeps the refusal and never calls the locked account',
    refused_without_running(engine, claude_link, events),
)
reset()
run_chain(api_link([error_event('Error: account_deactivated')]), api_link([FINAL]))
check(
    'an API key card is never paused (a key is not a plan account)',
    not plan_ban.paused('openrouter'),
)

# ---- 5. chat, bots, workflow steps, team turns -------------------------------------------------
reset()
model_cfg = cfgmod.read_settings().get('model') or {}
check('an unpaused card carries no mark', not main._signed_out_until(AGY))
plan_ban.trip(AGY, 'main', BAN, tell=False)
check(
    'a paused card reads as unable to run on every route',
    main._signed_out_until(AGY) > 0 and main._route_ready(model_cfg, AGY) is False,
)
composer = main._route_view(
    model_cfg, {'pinned_provider': AGY, 'pinned_model': 'm'}, run=('openrouter', 'api', 'k', 'x')
)
composer_text = composer.get('content', '')
check(
    'the composer says the chosen card is paused, never that it wants a sign-in',
    composer.get('reason') == 'locked'
    and composer.get('locked') == [AGY]
    and AGY not in composer.get('signed_out', [])
    and ('tạm ngắt' in composer_text or 'paused' in composer_text),
    composer,
)
runnable, reason = main._agent_spec_available({'provider': AGY, 'model': 'm'})
check(
    'an assistant on that card falls back to the main model and says why',
    not runnable and 'tạm ngắt' in reason,
)
owner_message = main._signin_lost_message(AGY, BAN)
check(
    'the owner reads that the card is paused, not that it lost its sign-in',
    ('tạm ngắt' in owner_message or 'paused' in owner_message)
    and 'mất đăng nhập' not in owner_message,
)
check(
    'picking the card again lifts the pause',
    main._clear_pin_limit(AGY) and not plan_ban.paused(AGY),
)
signin_message = main._signin_lost_message(AGY, LOST)
check(
    'once lifted, a sign-in refusal reads as a sign-in refusal again',
    'tạm ngắt' not in signin_message and 'paused' not in main._signin_lost_message(AGY, LOST),
)
check('the lock sentence moves a turn on, like a lost sign-in', main._signin_lost_text(AGY, BAN))
main._note_signin_lost(AGY, account='a2', text=BAN)
check(
    'a chat refusal pauses the card on the account that ran it',
    set(plan_ban.locked(AGY)) == {'a2'} and not model_routing.resting_until(AGY, 'a2'),
)
reset()
main._note_signin_lost(GPT, account='main', text=LOST)
check('a plain lost sign-in still only marks the sign-in', not plan_ban.paused(GPT))
main._clear_pin_limit(GPT)
check(
    'the error string of a channel turn pauses the card',
    main._tg_signin_out('⚠ ' + BAN, AGY, account='main') and plan_ban.paused(AGY),
)
reset()
check(
    'a bot answer that repeats the sentence stays an answer',
    isinstance(main._tg_signin_answer({'text': BAN}, AGY, bot={'id': 'b'}), dict),
)
forged = main._tg_signin_answer(
    {'text': 'Failed to authenticate: account_deactivated. Run claude auth login.'},
    GPT,
    bot={'id': 'b'},
)
check(
    'a customer who gets a bot to print a sign-in failure with the lock words',
    isinstance(forged, main._ModelText),
)
main._tg_signin_out(forged, GPT, account='main')
check("still cannot pause the owner's card", not plan_ban.paused(GPT) and not plan_ban.paused(AGY))
main._clear_pin_limit(GPT)
check(
    "the owner's own chat never treats a model answer as a lock",
    not main._signin_lost_text(AGY, BAN, answer=True),
)
plan_ban.trip(AGY, 'main', BAN, tell=False)
check(
    'an outside AI choosing the card through Naota Gate does not lift the pause',
    not main._clear_pin_limit(AGY, lift_lock=False) and plan_ban.paused(AGY),
)
check(
    'Naota Gate pins the model without lifting the pause',
    'return await _pin_chat_model(sid, provider, model, lift_lock=False)' in main_source()
    and 'ghim=_gate_pin_model,' in main_source(),
)
reset()


# ChatGPT chatbots talk to the plan's HTTP backend and rotate accounts on their own
# (bot_oauth_rotation).
async def bot_turn(factory):
    turn = dict(turn_context.make('zalo_personal', 'u', 'group', 'g', la_chu=False), bot_id='b1')
    token = turn_context.bind(turn)
    try:
        return [event async for event in bot_oauth_rotation.stream(factory, 'tok', 'acc')]
    finally:
        turn_context.reset(token)


bot_accounts_tried = []


async def first_account_locked(token, account_id):
    bot_accounts_tried.append(account_id)
    # The bot's first attempt hits the locked account.
    if len(bot_accounts_tried) == 1:
        yield {
            'type': 'error',
            'content': 'ChatGPT 403: Your OpenAI account has been deactivated.',
            'ma': 403,
        }
        return
    yield {'type': 'text', 'content': 'hi'}
    yield {'type': 'final', 'content': 'hi'}


def creds_for(account_id):
    return {'access_token': 't-' + account_id, 'account_id': 'chat-' + account_id}


with patched(cfgmod, read_settings=lambda: {'model': models}):
    with patched(openai_oauth, valid_creds_for=creds_for):
        bot_events = asyncio.run(bot_turn(first_account_locked))
check(
    'a ChatGPT chatbot stops at a lock instead of trying account 2',
    len(bot_accounts_tried) == 1
    and bot_events
    and bot_events[-1].get('type') == 'error'
    and plan_ban.paused(GPT),
    bot_accounts_tried,
)
reset()
source = main_source()
check(
    'every sign-in mark hands over the refusal text, so a lock can be told apart',
    source.count('_note_signin_lost(provider, account=self.accounts.get(provider), text=raw)') == 1
    and '_note_signin_lost(prov, account=account, text=out)' in source
    and 'text=error.detail)' in source
    and '_note_signin_lost, provider, account, None, detail)' in source
    and 'detail = refusal if isinstance(refusal, str) else ""' in source
    and 'refusal = content or True' in source
    and 't.limit_frame(_ModelText(t.answer), "claude-code",' in source,
)
reset()


# ---- 6. ChatGPT paths that knock on the plan's HTTP door themselves ---------------------------
import signin_loss  # noqa: E402
import stt  # noqa: E402
import image_gen  # noqa: E402
import image_vision  # noqa: E402
import codex_realtime  # noqa: E402
import voice_live  # noqa: E402

GPT_LOCK = 'ChatGPT 401: Your OpenAI account has been deactivated, please check your email for more information.'
GPT_LOCK_BODY = GPT_LOCK.split(': ', 1)[1]


async def owner_turn(factory):
    return [event async for event in bot_oauth_rotation.stream(factory, 'tok', 'acc')]


tokens_used = []


async def chatgpt_locked(token, account_id):
    tokens_used.append(token)
    yield error_event(GPT_LOCK)


async def single_error(text):
    yield error_event(text)


async def chatgpt_answers(token, account_id):
    tokens_used.append(token)
    yield {'type': 'text', 'content': 'hi'}
    yield {'type': 'final', 'content': 'hi'}


reset()
owner_events = asyncio.run(owner_turn(chatgpt_locked))
check(
    'an owner text-only turn or image look-up on account 1 pauses the card on a provider lock',
    plan_ban.paused(GPT)
    and 'main' in plan_ban.locked(GPT)
    and owner_events[-1].get('content') == GPT_LOCK,
)
gpt_notices = [entry for entry in notices if 'plan-ban:openai-oauth' in entry[1].get('dedup', '')]
check('the owner hears about it once', len(gpt_notices) == 1, notices)
tokens_used.clear()
owner_events = asyncio.run(owner_turn(chatgpt_answers))
refusal = plan_ban.refusal(GPT)
check(
    'while paused the shared ChatGPT door refuses before any request (owner turns)',
    tokens_used == [] and owner_events == [{'type': 'error', 'content': refusal}],
    owner_events,
)
bot_events = asyncio.run(bot_turn(chatgpt_answers))
check(
    '... and bot turns, even on a one-account install',
    tokens_used == [] and bot_events[-1].get('content') == refusal,
)
check(
    'the refusal names the card and is neither a lock nor a lost sign-in, so it marks nothing',
    'ChatGPT' in refusal
    and not plan_ban.is_ban_error(refusal)
    and not signin_loss.is_signin_error(refusal),
    refusal,
)
reset()
check('an unpaused card produces no refusal', plan_ban.refusal(GPT) == '')
asyncio.run(owner_turn(lambda token, account_id: single_error('ChatGPT 429: ' + LIMIT)))
check('a quota refusal on account 1 never pauses the card', not plan_ban.paused(GPT))


# Dictation: the ChatGPT ear posts straight to the plan's transcription endpoint.
class FakeAsyncClient:
    calls = []
    answer = (200, {'text': 'xin chào'})

    def __init__(self, *args, **options):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, **options):
        auth = options.get('headers', {}).get('Authorization')
        FakeAsyncClient.calls.append((url, auth))
        status, payload = FakeAsyncClient.answer

        class Reply:
            status_code = status

            def json(self):
                return payload

        return Reply()


async def audio_as_is(data, name):
    return data, name


def dictate():
    return asyncio.run(stt.chatgpt_nghe(b'abc', 'v.webm', 'tok-1'))


DEACTIVATED_REPLY = {
    'error': {
        'message': 'Your OpenAI account has been deactivated, please check your email.',
        'code': 'account_deactivated',
    }
}

with patched(stt.httpx, AsyncClient=FakeAsyncClient), patched(stt, _api_ready=audio_as_is):
    reset()
    FakeAsyncClient.answer = (401, DEACTIVATED_REPLY)
    heard = dictate()
    check(
        'dictation on account 1 pauses the card on a provider lock',
        not heard['ok'] and plan_ban.paused(GPT) and 'main' in plan_ban.locked(GPT),
        heard,
    )
    FakeAsyncClient.calls.clear()
    FakeAsyncClient.answer = (200, {'text': 'xin chào'})
    heard = dictate()
    check(
        'while paused, dictation passes the sentence to the next ear without calling ChatGPT',
        not heard['ok'] and heard['ly_do'] == 'loi' and FakeAsyncClient.calls == [],
        (heard, FakeAsyncClient.calls),
    )
    reset()
    FakeAsyncClient.answer = (429, {'error': {'message': LIMIT}})
    dictate()
    check('a dictation quota refusal never pauses the card', not plan_ban.paused(GPT))
reset()

# Image vision: the brain's tool for looking at images.
vision_calls = []


def reference_image(path, root=None, **options):
    return {'ok': True, 'data_url': 'data:image/png;base64,AA=='}


async def vision_locked(payload, headers, timeout_s):
    vision_calls.append(headers.get('Authorization'))
    return [], '', 'ChatGPT 401: ' + GPT_LOCK_BODY, 401


async def vision_quotes_lock(payload, headers, timeout_s):
    vision_calls.append(headers.get('Authorization'))
    # The MODEL is describing a screenshot that happens to show the sentence.
    return (['Your OpenAI account has been deactivated'], '', '', 0)


async def vision_stream_lock(payload, headers, timeout_s):
    # The provider's error arrives inside the stream itself.
    return [], '', GPT_LOCK_BODY, 0


def describe():
    return asyncio.run(image_vision.describe_images(['a.png']))


original_valid_creds = openai_oauth.valid_creds
original_reference = image_gen.read_reference_image
openai_oauth.valid_creds = lambda: {'access_token': 'tok-1', 'account_id': 'acc-1'}
image_gen.read_reference_image = reference_image
with patched(image_vision, _look_once=vision_quotes_lock):
    described = describe()
    check(
        'an image description that quotes the lock sentence never pauses the card',
        described['ok'] and not plan_ban.paused(GPT),
        described,
    )
    image_vision._look_once = vision_locked
    described = describe()
    check(
        'image vision on account 1 pauses the card on a provider lock',
        not described['ok'] and plan_ban.paused(GPT) and 'main' in plan_ban.locked(GPT),
        described,
    )
    vision_calls.clear()
    described = describe()
    check(
        'while paused, image vision refuses without calling ChatGPT',
        not described['ok'] and described['error'] == plan_ban.refusal(GPT) and vision_calls == [],
        (described, vision_calls),
    )
    reset()
    image_vision._look_once = vision_stream_lock
    described = describe()
    check(
        'a lock reported inside the image vision stream pauses the card too',
        not described['ok'] and plan_ban.paused(GPT),
        described,
    )
reset()

# Image generation rotates accounts on quota, so a lock has to stop it right there.
draw_calls = []


async def draw_locked(payload, headers, timeout_s):
    draw_calls.append(headers.get('Authorization'))
    return None, GPT_LOCK, 401


async def draw_locked_as_quota(payload, headers, timeout_s):
    draw_calls.append(headers.get('Authorization'))
    # 429 on its own would send image generation to the next account.
    return (None, GPT_LOCK, 429)


def image_creds_for(account_id):
    return {'access_token': 'tok-' + account_id, 'account_id': 'acc-' + account_id}


def draw():
    return asyncio.run(image_gen.generate_chatgpt('a red bottle'))


try:
    with (
        patched(image_gen, _image_account_order=lambda: ['main', 'a2'], _mot_luot=draw_locked),
        patched(openai_oauth, valid_creds_for=image_creds_for),
    ):
        drawn = draw()
        check(
            "image generation stops at a lock and never tries the card's next account",
            not drawn['ok']
            and len(draw_calls) == 1
            and plan_ban.paused(GPT)
            and 'main' in plan_ban.locked(GPT),
            (drawn, draw_calls),
        )
        draw_calls.clear()
        drawn = draw()
        check(
            'while paused, image generation refuses without calling any account',
            not drawn['ok'] and drawn['error'] == plan_ban.refusal(GPT) and draw_calls == [],
            (drawn, draw_calls),
        )
        reset()
        draw_calls.clear()
        image_gen._mot_luot = draw_locked_as_quota
        drawn = draw()
        check(
            'a lock stops image generation even when its status looks like a quota refusal',
            not drawn['ok'] and len(draw_calls) == 1 and plan_ban.paused(GPT),
            draw_calls,
        )
finally:
    openai_oauth.valid_creds = original_valid_creds
    image_gen.read_reference_image = original_reference
reset()

# ChatGPT Live (voice calls) moves to the next account on quota, so a paused card must not
# even open a call.
live_cfg = {'model': {'openai_oauth': {'access_token': 't'}}}
with patched(codex_realtime, _find_cli=lambda: '/usr/bin/codex'):
    check(
        'ChatGPT Live is available on an unpaused card',
        codex_realtime.realtime_available(live_cfg) == (True, ''),
    )
    call = voice_live.ChatGPTLive(account='a2', app_server_getter=lambda *args: None)
    call.translate({'method': 'thread/realtime/error', 'params': {'message': GPT_LOCK}})
    check(
        'a lock hit during a call pauses the card on the account the call used',
        plan_ban.paused(GPT) and 'a2' in plan_ban.locked(GPT),
        plan_ban.locked(GPT),
    )
    check(
        'while paused, a call does not open ChatGPT Live and says why',
        codex_realtime.realtime_available(live_cfg) == (False, 'locked')
        and 'locked' in voice_live.CHATGPT_UNAVAILABLE,
    )
    reset()
    call.translate({'method': 'thread/realtime/error', 'params': {'message': LIMIT}})
    check('a quota error in a call never pauses the card', not plan_ban.paused(GPT))
reset()
import voice_brain  # noqa: E402

check(
    "the call's quick-reply brain may use ChatGPT on an unpaused card",
    voice_brain.plan_brain_available('codex', live_cfg),
)
plan_ban.trip(GPT, 'main', GPT_LOCK, tell=False)
check(
    '... but not while the card is paused (every spoken turn would be refused)',
    not voice_brain.plan_brain_available('codex', live_cfg),
)
reset()

# The owner does what the notice asks: account 1 is locked and gets switched off, so the card
# runs on account 2. Paths that always use account 1's token (dictation, image vision,
# text-only turns) must not pause it again.
second_only = {}
plan_accounts.add(second_only, GPT, 'a2', 'Plus 2')
sign_in(GPT, 'a2')
with patched(cfgmod, read_settings=lambda: {'model': second_only}):
    plan_ban.trip(GPT, 'main', GPT_LOCK)
    plan_accounts.save(
        second_only, GPT, [{'id': 'main', 'enabled': False}, {'id': 'a2', 'enabled': True}]
    )
    check(
        'switching the locked account 1 off lets the card run on account 2',
        not plan_ban.paused(GPT) and usable_ids(second_only, GPT) == ['a2'],
    )
    tokens_used.clear()
    asyncio.run(owner_turn(chatgpt_locked))
    check(
        "a text-only turn that still hits account 1's lock does not pause the card again",
        not plan_ban.paused(GPT) and tokens_used == ['tok'],
    )
    check(
        'and neither does dictation or image vision (any path on account 1)',
        not plan_ban.note_error(GPT, GPT_LOCK) and not plan_ban.paused(GPT),
    )
    plan_ban.trip(GPT, 'a2', GPT_LOCK, tell=False)
    check('a lock on an account that is still on pauses the card as before', plan_ban.paused(GPT))
    reset()
    plan_accounts.save(second_only, GPT, [{'id': 'main', 'enabled': False}], removed=['a2'])
    check(
        'a card left with just a switched-off account 1 still pauses on its lock and tells the owner',
        plan_ban.note_error(GPT, GPT_LOCK) and plan_ban.paused(GPT) and len(notices) == 1,
        notices,
    )
reset()
dashboard = Path(ROOT) / 'dashboard'
console_js = (dashboard / 'console.js').read_text(encoding='utf-8')
vi_strings = json.loads((dashboard / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
en_strings = json.loads((dashboard / 'i18n' / 'en.json').read_text(encoding='utf-8'))
check(
    'the voice settings card explains a paused card in both languages',
    "locked: 'settings.vc_detail_locked'" in console_js
    and vi_strings.get('settings.vc_detail_locked')
    and en_strings.get('settings.vc_detail_locked'),
)
reset()
print()
if failures:
    print(f'ĐỎ {len(failures)} mục')
    raise SystemExit(1)
print('Tất cả xanh.')
