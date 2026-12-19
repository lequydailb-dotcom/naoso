"""The background router (_FallbackChain): a helper engine that dies WHILE RUNNING hands over to
Claude, then to the strongest free OpenRouter model. The real case: Codex ran out of ChatGPT quota,
reminders died, and the only sign was a warning on Telegram.

Run:  python tests/run.py aux_fallback    (offline)."""

import _paths  # noqa: F401  (adds server/ to sys.path, see tests/python/_paths.py)
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-auxfb-test-')

import aux_engine  # noqa: E402

failed = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


class ScriptedEngine:
    """Follows the ClaudeSDK contract: query() yields event dicts."""

    def __init__(self, events=None, available=True, raise_exc=None, provider=None):
        self.events = list(events or [])
        self.available = available
        self.raise_exc = raise_exc
        self.ran = 0
        self.session_id = None
        if provider:
            self.provider = provider

    def is_available(self):
        return self.available

    def reset_session(self):
        self.session_id = None

    async def query(self, _prompt):
        self.ran += 1
        if self.raise_exc:
            raise self.raise_exc
        for event in self.events:
            yield event


def final(text):
    return {'type': 'final', 'content': text}


def error(text):
    return {'type': 'error', 'content': text}


TOOL_CALL = {'type': 'tool_call', 'name': 'y'}


def run_links(*links):
    chain = aux_engine._FallbackChain(list(links))

    async def drain():
        return [event async for event in chain.query('lam viec')]

    return asyncio.run(drain())


def is_chain(engine):
    return type(engine).__name__ == '_FallbackChain'


# ---- the first link works: later links are never touched ----
first = ScriptedEngine([{'type': 'tool_call', 'name': 'x'}, final('xong')])
spare = ScriptedEngine([final('claude day')])
events = run_links(first, spare)
check('first link fine: its own events come back', events[-1] == final('xong'))
check('first link fine: the next link does NOT run', spare.ran == 0)

# ---- the first link is out of quota (the Codex case): the second one saves the job ----
spare = ScriptedEngine([final('claude cứu')])
events = run_links(ScriptedEngine([error("Codex: You've hit your usage limit.")]), spare)
check('out of quota: the final comes from Claude', events[-1]['content'] == 'claude cứu')
check(
    "out of quota: the dead link's error does NOT leak out",
    all(event.get('type') != 'error' for event in events),
)
check('out of quota: Claude runs exactly once', spare.ran == 1)

# ---- THREE links: helper dead, Claude dead too, free OpenRouter saves it ----
helper = ScriptedEngine([error('quota het')])
claude = ScriptedEngine(raise_exc=RuntimeError('claude cung het han muc'))
free_model = ScriptedEngine([final('free model cuu ca lang')], provider='openrouter')
events = run_links(helper, claude, free_model)
check(
    'three links: the first two die and free OpenRouter answers',
    events[-1]['content'] == 'free model cuu ca lang',
)
check(
    'three links: each one is tried',
    helper.ran == 1 and claude.ran == 1 and free_model.ran == 1,
)

# ---- a silent link (no final) or an unavailable one counts as dead ----
events = run_links(ScriptedEngine([]), ScriptedEngine([final('co final')]))
check('silent link: the next one answers', events[-1]['content'] == 'co final')
# (spec 2.7) A link that already called a tool and then broke ends the chain: replaying the prompt
# elsewhere could send the same message twice, so the next link must NOT run and the caller gets
# the error instead.
must_not_run = ScriptedEngine([final('khong duoc chay')])
events = run_links(ScriptedEngine([TOOL_CALL]), must_not_run)
check(
    'broken after a tool call: the chain stops, the next link stays idle',
    must_not_run.ran == 0 and events[-1]['type'] == 'error',
)
events = run_links(ScriptedEngine([TOOL_CALL, error('quota het')]), must_not_run)
check(
    'a tool call, then out of quota: still stops',
    must_not_run.ran == 0 and events[-1]['type'] == 'error',
)

# ---- Claude Code closes a failed turn with a FINAL marked is_error (out of usage, API 429). That
# final is the provider's error, not a result: try the next link and never report it as success.
CLAUDE_REFUSAL = {
    'type': 'final',
    'content': "You're out of extra usage · resets 3pm (UTC)",
    'is_error': True,
    'subtype': 'success',
}
rescue = ScriptedEngine([final('next link did it')])
events = run_links(ScriptedEngine([CLAUDE_REFUSAL]), rescue)
check(
    'is_error final: the next link runs',
    rescue.ran == 1 and events[-1] == final('next link did it'),
)
check('is_error final: never passed on', all(not event.get('is_error') for event in events))
events = run_links(ScriptedEngine([CLAUDE_REFUSAL]))
check(
    'is_error final with no link left: the caller gets an error with the provider text',
    events[-1]['type'] == 'error' and 'out of extra usage' in events[-1]['content'],
)
must_not_run = ScriptedEngine([final('khong duoc chay')])
events = run_links(ScriptedEngine([TOOL_CALL, CLAUDE_REFUSAL]), must_not_run)
check(
    'is_error final after a tool call: the chain stops with the error',
    must_not_run.ran == 0
    and events[-1]['type'] == 'error'
    and 'out of extra usage' in events[-1]['content'],
)
offline = ScriptedEngine(available=False)
events = run_links(offline, ScriptedEngine([final('truc tiep')]))
check(
    'unavailable link: skipped straight away, never run',
    events[-1]['content'] == 'truc tiep' and offline.ran == 0,
)

# ---- every link dead: the real error comes out instead of being swallowed ----
events = run_links(ScriptedEngine([error('quota')]), ScriptedEngine(available=False))
check(
    'whole chain dead: the error is surfaced for the caller to report',
    events[-1]['type'] == 'error',
)

# ---- a "Not logged in" final (Claude CLI never signed in) is a DEAD link, not a result ----
# The real case: a machine signed in to Gemini only, background work defaulting to Claude, and
# every learn pass reading "Not logged in · Please run /login" as if it were the manifest.
backup = ScriptedEngine([final('nao chinh cuu')])
events = run_links(ScriptedEngine([final('Not logged in · Please run /login')]), backup)
check('signed-out final: the next link answers', events[-1]['content'] == 'nao chinh cuu')
check(
    'signed-out final: it does NOT leak out',
    all('Not logged in' not in (event.get('content') or '') for event in events),
)
long_answer = 'x' * 500 + ' please run /login'
events = run_links(
    ScriptedEngine([final(long_answer)]), ScriptedEngine([final('khong duoc dung toi')])
)
check(
    'a LONG final that mentions login is still real content', events[-1]['content'] == long_answer
)
events = run_links(ScriptedEngine([final('Invalid API key · Please run /login')]))
check('every link signed out: the error is surfaced', events[-1]['type'] == 'error')

# ---- attribute contract: writes go to EVERY link, reads come from the first; available if any ----
head, middle, tail = ScriptedEngine(), ScriptedEngine(), ScriptedEngine()
chain = aux_engine._FallbackChain([head, middle, tail])
chain.max_wall_s = 300
check(
    'setting an attribute reaches EVERY link',
    head.max_wall_s == middle.max_wall_s == tail.max_wall_s == 300,
)
head.tag = 'reminder'
check('reading an attribute uses the first link', chain.tag == 'reminder')
head.available = False
middle.available = False
check('is_available is true if any link is', chain.is_available() is True)
tail.available = False
check('every link off: is_available is False', chain.is_available() is False)

# ---- ranking free OpenRouter models: a stronger family wins, then the bigger size ----
score = aux_engine._score_free_model
check(
    'deepseek-r1 outranks a llama of similar size',
    score('deepseek/deepseek-r1:free') > score('meta-llama/llama-3.1-8b:free'),
)
check(
    'same family: 70b outranks 8b',
    score('meta-llama/llama-3.3-70b:free') > score('meta-llama/llama-3.1-8b:free'),
)
check(
    'an unknown id does not crash and ranks lowest',
    score('ai21/jamba-x:free') <= score('qwen/qwen3-32b:free'),
)

# ---- pick_openrouter_free reuses a fresh cache (no network in the test) ----
aux_engine._OR_FREE_CACHE.update(ts=aux_engine.time.time(), model='test/model-cache:free')
picked = asyncio.run(aux_engine.pick_openrouter_free('k'))
check('a cache that has not expired is used', picked == 'test/model-cache:free')

# ---- swap() builds the chain the settings call for ----
WITH_OR_KEY = {'model': {'openrouter_key': 'sk-or-test', 'auxiliary': {}}}
WITHOUT_KEYS = {'model': {'auxiliary': {}}}
CLAUDE_DEFAULT = {'provider': 'anthropic-cli', 'model': ''}


def chain_links(engine):
    return engine._all()


swapped = aux_engine.swap(
    ScriptedEngine(), spec={'provider': 'openrouter', 'model': 'x/y'}, settings=WITH_OR_KEY
)
check('an API provider gives a fallback chain', is_chain(swapped))
plain = ScriptedEngine()
check(
    'Claude without an OpenRouter key: the engine comes back unwrapped',
    aux_engine.swap(plain, spec=CLAUDE_DEFAULT, settings=WITHOUT_KEYS) is plain,
)
swapped = aux_engine.swap(ScriptedEngine(), spec=CLAUDE_DEFAULT, settings=WITH_OR_KEY)
check(
    'Claude with an OpenRouter key: wrapped as [Claude, free OpenRouter]',
    is_chain(swapped)
    and len(chain_links(swapped)) == 2
    and getattr(chain_links(swapped)[1], 'provider', '') == 'openrouter',
)
swapped = aux_engine.swap(
    ScriptedEngine(), spec={'provider': 'openrouter', 'model': ''}, settings=WITH_OR_KEY
)
check(
    'helper is openrouter with no model: the free link is not added twice',
    is_chain(swapped) and len(chain_links(swapped)) == 2,
)

# ---- the MAIN brain is the backup when background work defaults to Claude (Gemini-only box) ----
MAIN_GEMINI = {
    'model': {
        'gemini_api_key': 'g-key',
        'auxiliary': {},
        'main': {'provider': 'gemini', 'model': 'gemini-2.5-flash-lite'},
    }
}
swapped = aux_engine.swap(ScriptedEngine(), spec=CLAUDE_DEFAULT, settings=MAIN_GEMINI)
backup_link = (
    chain_links(swapped)[1] if is_chain(swapped) and len(chain_links(swapped)) > 1 else None
)
check(
    'default Claude helper plus a Gemini main: chain is [Claude, main Gemini]',
    is_chain(swapped)
    and len(chain_links(swapped)) == 2
    and getattr(backup_link, 'provider', '') == 'gemini'
    and getattr(backup_link, 'model', '') == 'gemini-2.5-flash-lite',
)
check(
    'main_spec reads the main brain',
    aux_engine.main_spec(MAIN_GEMINI) == {'provider': 'gemini', 'model': 'gemini-2.5-flash-lite'},
)
# A Claude main (the default) adds nothing, which the cases above already cover. A main on the
# helper's own provider must not be added a second time.
BOTH_GEMINI = {
    'model': {
        'gemini_api_key': 'g-key',
        'auxiliary': {'provider': 'gemini', 'model': 'm1'},
        'main': {'provider': 'gemini', 'model': 'm2'},
    }
}
swapped = aux_engine.swap(ScriptedEngine(), settings=BOTH_GEMINI)
check(
    'main on the same provider as the helper: just [Gemini, Claude], no duplicate',
    is_chain(swapped) and len(chain_links(swapped)) == 2,
)
# A main provider with no background builder (antigravity-cli) is skipped quietly.
MAIN_ANTIGRAVITY = {
    'model': {'auxiliary': {}, 'main': {'provider': 'antigravity-cli', 'model': 'x'}}
}
claude_only = ScriptedEngine()
check(
    'a main without a background builder leaves the Claude engine as it is',
    aux_engine.swap(claude_only, spec=CLAUDE_DEFAULT, settings=MAIN_ANTIGRAVITY) is claude_only,
)

# ---- final_loi_dang_nhap spots the real patterns and nothing else ----
signed_out = aux_engine.final_loi_dang_nhap
check('catches Not logged in', signed_out('Not logged in · Please run /login'))
check(
    'catches an expired OAuth session',
    signed_out('Failed to authenticate: OAuth session expired and could not be refreshed'),
)
check('an empty final is not a sign-in error', not signed_out(''))
check(
    'long content is not mistaken for one',
    not signed_out('bao cao ' * 100 + 'please run /login'),
)

print()
if failed:
    print(f'FAIL {len(failed)} test: ' + ', '.join(failed))
    sys.exit(1)
print('TẤT CẢ PASS')
