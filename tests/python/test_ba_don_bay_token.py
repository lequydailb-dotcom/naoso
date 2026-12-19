"""The three token levers left once the saving mode itself worked.

    python tests/run.py ba_don_bay_token

Background, measured on a real machine. With the saving mode working, the numbers showed that
what Naota can trim is FAR smaller than expected:

  - Rules plus memory came to 9,749 tokens and tool descriptions to 896, so Naota's own wrapping
    was about 10,600 tokens.
  - The REAL input per turn ranged from 35,720 to 412,730 tokens, and the 24-hour table put Full
    at 103,997 against Optimised at 90,743: only 13% less.
  - The "Out" column was 266 to 1,496 tokens. Input was 88 to 340 times output.
  - The "Drift" column sat between minus 86% and minus 96%.

All three point at the same thing: most tokens are NOT in what Naota wraps but in the agentic
loop of the subscription engine. Codex takes the prompt and calls the model round after round,
each round resending the whole accumulated context. Naota never sees those rounds, only the total
at the end. So the three remaining levers, by impact:

  1. A SHORTCUT for questions that need no lookup: one direct round instead of the whole loop.
     Before this release the shortcut only ran on API-key engines, so "Siêu tiết kiệm" was just a
     name for people on a ChatGPT plan.
  2. ROTATING THE THREAD once it bloats: the subscription engine keeps its own transcript, and the
     only signal Naota has is the previous turn's input token count.
  3. CALIBRATING THE ESTIMATE: guessing seven times too low makes the block-before-overflow fence
     close to nonexistent.
"""

from _paths import ROOT, SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-3db-')

from fastapi import WebSocketDisconnect  # noqa: E402

import compaction  # noqa: E402
import config as cfg  # noqa: E402
import context_runtime  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402
from sessions import SessionStore  # noqa: E402

failed = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


def server_source(*parts):
    return SERVER.joinpath(*parts).read_text(encoding='utf-8')


BRAIN = Path(tempfile.mkdtemp(prefix='naota-3db-brain-'))
facts_dir = BRAIN / 'Memory' / 'facts'
facts_dir.mkdir(parents=True, exist_ok=True)
(BRAIN / 'Memory' / 'MEMORY.md').write_text('- [user] chu ho nuoc mam\n', encoding='utf-8')
(facts_dir / 'a.md').write_text(
    '---\ntype: user\n---\nChu ho kinh doanh nuoc mam.\n', encoding='utf-8'
)
(BRAIN / 'skills').mkdir(exist_ok=True)

MAIN_MODEL = 'gpt-5.6-luna'


def set_main_brain(provider, model):
    settings = cfg.read_settings()
    settings.setdefault('model', {})['main'] = {'provider': provider, 'model': model}
    cfg.write_settings(settings)
    asyncio.run(main.runtime_preset_set(level='max'))


set_main_brain('openai-oauth', MAIN_MODEL)
# On a real box the registry gets warmed by the chat turn's own background task
# (_schedule_registry_discovery_shadow). Done directly here so MCP is not needed.
main._CAPABILITY_REGISTRY.refresh_tools(str(BRAIN), [], {})


class OneMessageSocket:
    """Sends one message, then keeps listening until the turn closes, recording every frame."""

    cookies = {}

    def __init__(self, payload):
        self.pending = json.dumps(payload)
        self.sent = []

    async def accept(self):
        return None

    async def close(self, code=None):
        return None

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def receive_text(self):
        if self.pending is not None:
            message, self.pending = self.pending, None
            return message
        for _ in range(400):
            if any(frame.get('type') == 'turn_done' for frame in self.sent):
                break
            await asyncio.sleep(0.02)
        raise WebSocketDisconnect()


calls = {'codex': 0, 'direct': 0}


def reset_calls():
    calls['codex'] = 0
    calls['direct'] = 0


# Token counts the stand-in Codex reports, derived from the threshold constant and NOT typed in:
# the threshold was raised from 120k to one million after real use, and a hard-coded number here
# would quietly stop testing what it was written for the next time the threshold moves.
OVER_THRESHOLD = compaction.SUBSCRIPTION_THREAD_MAX_TOKENS + 30_000
UNDER_THRESHOLD = compaction.SUBSCRIPTION_THREAD_MAX_TOKENS // 2


class BloatedCodex:
    """Stand-in Codex whose reported input tokens are past the thread rotation threshold."""

    last_resume = 'chua chay'
    last_prompt = ''

    def __init__(self, **_options):
        self.session_id = None
        self.profile = None
        self.extra_config = []

    def is_available(self):
        return True

    async def query(self, prompt):
        calls['codex'] += 1
        BloatedCodex.last_resume = self.session_id
        BloatedCodex.last_prompt = prompt
        yield {
            'type': 'final',
            'content': 'codex tra loi',
            'session_id': 'thread-1',
            'tokens_in': OVER_THRESHOLD,
            'tokens_out': 400,
        }


async def do_nothing(*_args, **_kwargs):
    return None


def ignore(*_args, **_kwargs):
    return None


def direct_model_call(prov, key, model, messages, reasoning='off'):
    calls['direct'] += 1

    async def events():
        yield {'type': 'usage', 'input': 900, 'output': 60}
        yield {'type': 'text', 'content': 'duong tat tra loi'}

    return events()


def chat_turn(question, session_id, store):
    """Runs one dashboard chat turn through the real websocket handler, with the world faked."""
    runtime = ChatRuntime()
    socket = OneMessageSocket({'message': question, 'brain': 'brain', 'session_id': session_id})
    overrides = [
        (main, '_CHAT_RUNTIME', runtime),
        (main, 'get_store', lambda: store),
        (main.cfgmod, 'gate_active', lambda: False),
        (main, '_chat_provider', lambda _c: ('openai-oauth', 'oauth', '', MAIN_MODEL)),
        (main, '_brain_root', lambda _b: BRAIN),
        (main, '_reasoning_level', lambda _c: 'off'),
        (main, '_codex_safe_model', lambda m: m or MAIN_MODEL),
        (main, 'build_system_prompt', lambda *a, **k: 'LUAT ' * 400),
        (main.channel_context, 'build_channel_block', lambda *a, **k: ''),
        (main, 'claude_engine', lambda **k: type('C', (), {'session_id': None})()),
        (main, 'CodexCLI', BloatedCodex),
        (main, '_apply_codex_hub', ignore),
        (main.openai_oauth, 'write_codex_auth', ignore),
        (main, '_schedule_registry_discovery_shadow', ignore),
        (main, 'log_conversation', ignore),
        (main.usage_store, 'record', ignore),
        (main, '_schedule_cancel_action', do_nothing),
        (main.learn_feature, 'enqueue', do_nothing),
        (main, '_api_stream', direct_model_call),
        (main.compaction, 'maybe_compact', do_nothing),
    ]
    saved = [(target, name, getattr(target, name)) for target, name, _ in overrides]
    for target, name, value in overrides:
        setattr(target, name, value)

    async def run_until_idle():
        await main.websocket_endpoint(socket)
        for _ in range(120):
            if runtime.get_job(session_id) is None:
                break
            await asyncio.sleep(0.02)

    try:
        asyncio.run(run_until_idle())
    finally:
        for target, name, original in reversed(saved):
            setattr(target, name, original)

    def frames(kind):
        return [frame for frame in socket.sent if frame.get('type') == kind]

    return {
        'responses': frames('response'),
        'errors': frames('error'),
        'tools': [frame.get('content', '') for frame in frames('tool_call')],
    }


store = SessionStore(Path(os.environ['NAOTA_STATE_DIR']) / 'c.db')


def stored_session(session_id):
    return store.get_session(session_id) or {}


SIMPLE = 'entropy la gi'
NEEDS_DATA = 'doanh thu hom nay bao nhieu'

# ---- 1. Shortcut: a question needing no lookup does NOT go through the Codex loop ----
reset_calls()
simple_turn = chat_turn(SIMPLE, 's-tat', store)
check('a simple question never calls Codex', calls['codex'] == 0)
check('it calls the model directly, exactly ONE round', calls['direct'] == 1)
check('no error frame at all', not simple_turn['errors'])
check('CANARY: exactly ONE response frame, nothing sent twice', len(simple_turn['responses']) == 1)
if simple_turn['responses']:
    first_response = simple_turn['responses'][0]
    check(
        'CANARY: the shortcut turn still says which path it took',
        first_response.get('ctx_path') == 'fast',
    )
    check('and reports its input tokens', int(first_response.get('ctx_in') or 0) > 0)
# A shortcut turn skips Codex, so Codex's native thread never learns it happened. Keeping the
# thread link means the next Codex turn answers from a transcript MISSING both the last question
# and the last answer, and repeats itself or contradicts itself.
#
# The session must already have a real thread before this is checked, or every session starts
# empty and the check stays green with the fix removed (tried in reverse; that mutant got through).
chat_turn(NEEDS_DATA, 's-mach', store)  # a Codex turn, which creates the thread
check(
    'a session with a real Codex thread exists',
    stored_session('s-mach').get('codex_thread_id') == 'thread-1',
)
chat_turn(SIMPLE, 's-mach', store)  # a shortcut turn on the SAME session
check(
    'CANARY: after the shortcut the Codex thread link is dropped',
    not (stored_session('s-mach').get('codex_thread_id') or ''),
)

# ---- 2. A question that needs real data must NEVER take the shortcut ----
# This is the dangerous direction: shortcutting a lookup question means a made-up answer.
reset_calls()
chat_turn(NEEDS_DATA, 's-that', store)
check('CANARY: a question needing real data still goes through Codex', calls['codex'] == 1)
check('and does NOT take the shortcut', calls['direct'] == 0)

# Claude Code plan: older builds blocked it outright, because there was no direct call without an
# API key (the shortcut runs on _api_stream, and anthropic-cli fell into the API-key branch, so a
# hand-loosened config gave every simple question a 401). That path exists now, so it may take
# the shortcut too.


def shortcut_action(session_id, question):
    trace = main._CONTEXT_RUNTIME.start_turn(session_id, 'brain', 'dashboard')
    return main._FAST_PATH.prepare(
        trace, question, str(BRAIN), 'dashboard', 'anthropic-cli', 'opus', 'cli', False
    ).action


check(
    'CANARY: the Claude Code plan CAN now take the shortcut',
    shortcut_action('s-cli', SIMPLE) == 'execute',
)
check(
    'CANARY: but not for a question that needs real data',
    shortcut_action('s-cli2', NEEDS_DATA) == 'legacy',
)

# ---- 3. Rotating a bloated thread ----
bloated = stored_session('s-that')
check(
    "the previous turn's input tokens are recorded",
    int(bloated.get('last_input_tokens') or 0) == OVER_THRESHOLD,
)
check('the Codex thread is stored', bool(bloated.get('codex_thread_id')))
reset_calls()
rotated_turn = chat_turn('doanh thu tuan nay bao nhieu', 's-that', store)
check('CANARY: past the threshold the old thread is not resumed', BloatedCodex.last_resume is None)
check(
    'and the new thread CARRIES the history instead of starting blank',
    'KHÔI PHỤC NGỮ CẢNH' in BloatedCodex.last_prompt,
)
check('the user is told', any('mở mạch mới' in line for line in rotated_turn['tools']))
check(
    'a marker is saved so it does not rotate again and again',
    int(stored_session('s-that').get('thread_rotated_msg') or 0) > 0,
)

# The rule has two conditions, and every junk value must mean "not worth rotating yet".
should_rotate = compaction.nen_mach_thue_bao
check('below the threshold: no rotation', should_rotate(UNDER_THRESHOLD) is False)
# Real measurements: three turns in a row at 83k, 552k and 36k. The 552k one was heavy from its
# own work (a weather lookup), not a long thread, and the thread shrank again the next turn. The
# threshold must be high enough to leave that case alone.
check(
    'CANARY: a 552k turn as measured in practice does NOT rotate',
    should_rotate(552_000) is False,
)
check('above the threshold, never rotated before: rotate', should_rotate(OVER_THRESHOLD) is True)
check(
    'CANARY: right after a rotation it does NOT rotate again',
    should_rotate(OVER_THRESHOLD, msg_count=10, rotated_at=10) is False,
)
check(
    'enough new messages are needed before rotating again',
    should_rotate(OVER_THRESHOLD, msg_count=12, rotated_at=10) is False
    and should_rotate(OVER_THRESHOLD, msg_count=14, rotated_at=10) is True,
)
for junk in (None, 'abc', -5, 0):
    check(f'junk value {junk!r} counts as not worth rotating', should_rotate(junk) is False)

# ---- 4. Calibrating the estimate ----
calibration = context_runtime.ObserveRuntime(
    Path(tempfile.mkdtemp(prefix='naota-3db-rt-')), cfg.read_settings
)
db = calibration._conn()


def add_sample(provider, estimated, actual, index):
    trace = calibration.start_turn(f's-{provider}-{index}', 'brain', 'dashboard')
    db.execute(
        'UPDATE runtime_steps SET provider=?,estimated_input_tokens=?,'
        'actual_input_tokens=? WHERE id=?',
        (provider, estimated, actual, trace.step_id),
    )
    db.commit()


def add_samples(provider, estimated, actuals):
    for index, actual in enumerate(actuals):
        add_sample(provider, estimated, actual, index)


def factor(provider):
    return calibration._he_so_hieu_chinh(db, provider)


check('no samples yet: no calibration', factor('codex') == 1.0)
add_samples('codex', 15_000, [100_000, 90_000, 110_000, 70_000, 130_000, 95_000])
check(
    'CANARY: it learns that the real count is several times the estimate',
    5.0 < factor('codex') < 9.0,
)
add_samples('groq', 10_000, [9_000, 9_500, 10_000, 9_800, 9_200])
# Guessing HIGH is at worst overcautious; guessing LOW lets through exactly what the fence is
# there to stop. So the factor only ever goes up, never below one.
check(
    'CANARY: an engine that guesses close stays as it is, never scaled down',
    factor('groq') == 1.0,
)
add_samples('loan', 10, [100_000_000] * 5)
check(
    'CANARY: an absurd ratio is capped, not multiplied without limit',
    factor('loan') == context_runtime.ObserveRuntime._HIEU_CHINH_TRAN,
)
add_samples('it', 100, [500] * 4)
check('below the minimum sample count it does not calibrate yet', factor('it') == 1.0)
check('an empty provider breaks nothing', factor('') == 1.0)

# The factor must ACTUALLY be applied to the stored number, not just computed and dropped.
payload_meta = calibration.observe_payload(
    calibration.start_turn('s-ap', 'brain', 'dashboard'),
    [{'role': 'system', 'content': 'x' * 3000}, {'role': 'user', 'content': 'y' * 300}],
    provider='codex',
    model=MAIN_MODEL,
)
check(
    'CANARY: the stored number IS calibrated',
    payload_meta['estimated_input_tokens'] > payload_meta['estimated_input_tokens_raw'],
)
check(
    'and the raw number is kept for tracing back',
    payload_meta['estimated_input_tokens_raw'] > 0 and payload_meta['calibration_factor'] > 1,
)

# ---- 5. Provider-internal citation junk must never reach the screen ----
# Seen for real: a weather answer showed "Độ ẩm 70-99%. \ue200cite\ue202turn4view0\ue201", three
# Private Use characters that browsers draw as empty boxes. Worse than the look, it went straight
# into the chat history, so on the next turn Naota read it back and took "turn4view0" for a real
# source. Asked where the news came from, it said it only had the reference code turn4view0 and
# no source URL.
strip = engine.strip_provider_markers
cleaned = strip('Do am cao 70-99%. \ue200cite\ue202turn4view0\ue201\n\nAnh nen mang ao mua.')
check(
    'CANARY: the internal citation marks are stripped',
    '\ue200' not in cleaned and '\ue201' not in cleaned,
)
check(
    'without eating any real words of the answer',
    'Do am cao 70-99%.' in cleaned and 'Anh nen mang ao mua.' in cleaned,
)
check(
    'a fragment cut mid-mark by streaming is swept too',
    '\ue200' not in strip('abc\ue200cite\ue202turn4'),
)
check('plain text is left untouched', strip('Doanh thu 5 trieu.') == 'Doanh thu 5 trieu.')
for empty in ('', None):
    check(f'input {empty!r} breaks nothing', strip(empty) == empty)
# It has to be wired into BOTH outgoing text paths, or one strips while the other still leaks.
check(
    'CANARY: the Codex CLI branch strips',
    'engine.strip_provider_markers(' in server_source('claude_cli.py'),
)
engine_source = server_source('engine.py')
check(
    "CANARY: the ChatGPT plan's direct path strips too",
    "strip_provider_markers(obj.get('delta')" in engine_source,
)

# ---- 6. The re-seed of a new thread must be THICK ENOUGH ----
# This is where context is REALLY lost on rotation, and it runs against the threshold in a
# counterintuitive way: a higher threshold rotates more rarely, but every rotation drops further.
# At 120k, falling to 60,000 characters lost six times over; at one million the same ceiling loses
# fifty times over. The worry is losing context on long, heavy jobs, and this is exactly that spot.
history = [
    {'role': 'user' if index % 2 == 0 else 'assistant', 'content': f'noi dung luot {index} ' * 200}
    for index in range(120)
]
seed = compaction.bootstrap_prompt


def turns_kept(prompt):
    return prompt.count('<User>') + prompt.count('<Naota>')


reseeded = seed(history, 'cau hoi moi')
kept_now = turns_kept(reseeded)
kept_before = turns_kept(seed(history, 'cau hoi moi', max_chars=60_000))
check(
    'CANARY: the re-seed ceiling is thick enough for a long working session',
    compaction.CODEX_BOOTSTRAP_MAX_CHARS >= 300_000,
)
check(
    f'far more turns kept than the old ceiling ({kept_now} vs {kept_before})',
    kept_now > kept_before * 3,
)
check('the current question always survives whole', reseeded.endswith('cau hoi moi'))

# A compacted summary stands for dozens of turns that fell out of the budget. Dropping it to fit
# two more raw turns is the wrong trade, so it goes BEFORE the transcript and is never cut.
with_summary = seed(history, 'cau hoi moi', summary='Hai ben da chot kien truc Naota Gateway.')
check('CANARY: the compacted summary travels with the re-seed', 'Naota Gateway' in with_summary)
check(
    'and sits BEFORE the raw transcript',
    with_summary.find('Naota Gateway') < with_summary.find('<User>'),
)
check(
    'a session without a summary runs as before',
    seed(history, 'x', summary='') == seed(history, 'x'),
)
check('a junk summary breaks nothing', seed(history, 'x', summary='   ') == seed(history, 'x'))
# And it has to be WIRED into the real rotation path, not just accept a parameter nobody passes.
main_source = server_source('main.py')
check(
    'CANARY: the re-seed path REALLY passes the summary in',
    main_source.count('summary=t.row.get("compact_summary")') >= 3,
)

# ---- 7. The page must say CORRECTLY which level applies to which brain, and WHY a turn skipped
# the shortcut ----
# After picking Siêu tiết kiệm, the page still labelled it "does not apply to the brain in use"
# and chat still showed "Tối ưu". That label was WRONG: it hard-coded `kind == "api"` from when
# the shortcut only ran on API-key engines, and nobody fixed it when the ChatGPT plan got it.
# Reading the shortcut's provider_kinds directly keeps the page right whenever a brain is added.
# Check the real CODE LINE rather than "the text appears somewhere": the comment explaining the
# old bug quotes the hard-coded line, so a bare text search would go red for nothing. The same
# trap once kept an old test green while the bug was live.
fast_hop_lines = [
    line.strip() for line in main_source.split('\n') if line.strip().startswith('fast_hop =')
]
check(
    "CANARY: the 'does this level apply' label reads the REAL config, nothing hard-coded",
    fast_hop_lines == ['fast_hop = kind in shortcut_kinds'],
)


def max_level_for(provider, model):
    set_main_brain(provider, model)
    return asyncio.run(main._uoc_tinh_tiet_kiem('brain'))['muc']['max']


check(
    'CANARY: the ChatGPT plan now gets Siêu tiết kiệm',
    max_level_for('openai-oauth', MAIN_MODEL)['ap_dung'] is True,
)
check(
    'an API-key brain still gets it',
    max_level_for('groq', 'llama-3.3-70b-versatile')['ap_dung'] is True,
)
check(
    'CANARY: the Claude Code plan gets it too',
    max_level_for('anthropic-cli', 'opus')['ap_dung'] is True,
)

# When a turn does NOT take the shortcut it must be able to say why. The reason was written to
# the trace from the start but never surfaced, so after picking a level and still seeing "Tối ưu"
# there was nothing to go on.
reasons = context_runtime.ObserveRuntime(
    Path(tempfile.mkdtemp(prefix='naota-3db-ld-')), cfg.read_settings
)


def reason_for(trace):
    rows = reasons.diagnostics_snapshot()['tasks']
    return [row for row in rows if row['task_id'] == trace.task_id][0].get('ly_do')


refused = reasons.start_turn('s-ld1', 'brain', 'dashboard')
reasons.pin_execution_path(refused, 'legacy', 1, 'fast-path-canary-v1', 'requires_live_data')
check(
    'CANARY: a turn that skipped the shortcut carries a REASON',
    reason_for(refused) == 'requires_live_data',
)
# Refused by one stage and then taken by a later one: show the LAST reason, not the first refusal,
# or a turn that did save would carry a label explaining why it did not.
handed_on = reasons.start_turn('s-ld2', 'brain', 'dashboard')
reasons.pin_execution_path(handed_on, 'legacy', 1, 'fast-path-canary-v1', 'outside_allocation')
reasons.pin_execution_path(handed_on, 'sources', None, 'adaptive-context-sources-v1', 'da_nhan')
check(
    'CANARY: a turn taken by a later stage gets the LAST reason',
    reason_for(handed_on) == 'da_nhan',
)
unpinned = reasons.start_turn('s-ld3', 'brain', 'dashboard')
check('a turn with no pinned path stays empty instead of inventing one', reason_for(unpinned) == '')

# The reason codes must REACH whoever reads them. That reader is the API, not the screen: the
# Saving page merged into Usage and dropped the "Recent turns" table with its reason column,
# because task_id, execution_path and reason codes are an operator's language and that audience
# was dropped. So make sure the way to fetch them is intact, or the reasons go down a well nobody
# draws from.
main_text = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check('the API still hands the reason out', '"vi_sao"' in main_text)
runtime_text = (ROOT / 'server' / 'context_runtime.py').read_text(encoding='utf-8')
check('and the runtime still writes the reason code to the trace', 'ly_do' in runtime_text)
fast_path_text = (ROOT / 'server' / 'fast_path_runtime.py').read_text(encoding='utf-8')
all_three = main_text + runtime_text + fast_path_text
common_codes = ('registry_stale', 'provider_kind_not_allowed', 'capability_selected')
check(
    'CANARY: the most common codes are still produced',
    all(code in all_three for code in common_codes),
)

# ---- 8. The shortcut for the CLAUDE CODE plan, and the safety net when a token breaks ----
# The Claude Code plan was once kept off the shortcut because no direct call worked without an API
# key. It was first opened by borrowing the CLI's OAuth token; that borrowing was later removed
# (Anthropic forbids it) and replaced by the `claude` binary itself. For the user nothing changed
# across the three releases: all three brain kinds get Siêu tiết kiệm.
canary_kinds = cfg._DEFAULT['context_runtime']['canary']['provider_kinds']
check(
    'CANARY: the shortcut is open to all three brain kinds',
    set(canary_kinds) >= {'api', 'oauth', 'cli'},
)
check(
    "CANARY: the hard block on 'cli' is gone",
    'cli_khong_co_duong_goi_thang' not in server_source('fast_path_runtime.py'),
)
# HOW the Claude plan takes the shortcut changed, not WHETHER it can. It used to read Claude
# Code's OAuth access token and call /v1/messages directly, which Anthropic forbids (see
# server/claude_auth.py). Now the shortcut runs through the `claude` binary, still with no API key,
# and keeps the saving thanks to a BARE system prompt (`tiet_kiem=True` drops the claude_code
# preset; with the preset Claude Code puts the full prompt back and eats the whole saving).
# Look for CODE tokens, not words: two docstrings in engine.py name the old parameter to explain
# why it was removed, and a bare word search would turn the canary red over that explanation.
# `Bearer {` is NOT on the banned list: OpenRouter, Groq and Gemini all legitimately authenticate
# with `Bearer <api_key>`. What marks the forbidden path is the beta header `oauth-`, which only a
# Pro/Max sign-in token needs.
check(
    'CANARY: engine.py no longer sends a sign-in token to api.anthropic.com',
    'oauth_token=' not in engine_source and '"oauth-2025-04-20"' not in engine_source,
)
check(
    'CANARY: main no longer digs out the Claude Code OAuth token',
    'claude_models.oauth_token' not in main_source,
)
check(
    'the Claude plan takes the shortcut through the official engine, still with no API key',
    '_claude_sub_stream(model, messages, reasoning, tiet_kiem=True)' in main_source,
)
check(
    'and that shortcut keeps the saving (bare system prompt)',
    'system_prompt_raw' in server_source('claude_sdk_engine.py'),
)

# Claude Code aliases (haiku/opus) are NOT model ids the API accepts; sending one is a 404.
settings = cfg.read_settings()
settings.setdefault('model', {}).setdefault('catalog', {})['claude'] = [
    'haiku',
    'opus',
    'claude-haiku-4-5-20251001',
    'claude-opus-4-8',
]
cfg.write_settings(settings)
api_model = main._claude_api_model
check(
    'CANARY: an alias is translated to the real model id',
    api_model('haiku') == 'claude-haiku-4-5-20251001',
)
check('a full id is kept as is', api_model('claude-opus-4-8') == 'claude-opus-4-8')
check(
    'an unknown name comes back unchanged, no guessing at another',
    api_model('khong-co-that') == 'khong-co-that' and api_model('') == '',
)

# Safety net: the shortcut pins "fast" when it takes a turn. If it comes back empty-handed
# (expired token, provider refusal) the turn falls back to the full engine, and it must GIVE BACK
# the pin, or a turn run by the full engine still wears the "Tức thì" label and the saving figure
# is inflated by exactly the turns that saved nothing.
pins = context_runtime.ObserveRuntime(
    Path(tempfile.mkdtemp(prefix='naota-3db-nha-')), cfg.read_settings
)
fast_turn = pins.start_turn('s-nha', 'brain', 'dashboard')
pins.pin_execution_path(fast_turn, 'fast', 1, 'fast-path-canary-v1', 'admitted')
check('the shortcut can pin', fast_turn.execution_path == 'fast')
check(
    'CANARY: the pin is released after an empty-handed return',
    pins.nha_ghim_duong(fast_turn, 'fast') is True,
)
check('and the label is back to unassigned', fast_turn.execution_path == 'unassigned')
check(
    'once released, a later stage can pin its real path',
    pins.pin_execution_path(fast_turn, 'sources', None, 'adaptive-context-sources-v1', 'x')
    == 'sources',
)
# One stage must NOT undo another stage's commitment.
sources_turn = pins.start_turn('s-nha2', 'brain', 'dashboard')
pins.pin_execution_path(sources_turn, 'sources', None, 'adaptive-context-sources-v1', 'x')
check(
    'CANARY: a path this stage did not pin cannot be released',
    pins.nha_ghim_duong(sources_turn, 'fast') is False and sources_turn.execution_path == 'sources',
)
check('no trace: skipped quietly', pins.nha_ghim_duong(None, 'fast') is False)

# And the caller has to REALLY release it, not merely have the function around.
check(
    'CANARY: a turn falling back to the engine REALLY releases the pin',
    '_CONTEXT_RUNTIME.nha_ghim_duong(t.trace, "fast")' in main_source,
)
check(
    "the subscription plan's shortcut runs in quiet-on-error mode",
    'im_lang_khi_loi=True' in main_source,
)

print(('\nFAILED: ' + ', '.join(failed)) if failed else '\nAll passed')
sys.exit(1 if failed else 0)
