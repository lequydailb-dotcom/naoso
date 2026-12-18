"""When dictation ends, the MAIN brain rewrites what the mic heard, using the chat for context.

    python tests/run.py transcript_rewrite

The owner's words: "nói xong ấn Enter hoặc ấn tắt thì nó tự dùng mô hình viết lại thành câu
đúng ngữ cảnh", "đừng chỉ sửa vài từ, hãy sửa cả cấu trúc", "dùng ngay chính mô hình chính".
No network: the main brain (`transcript_fix._ASK`) and the quick API call are fakes. Pinned: the
prompt holds the heard sentence, the vocabulary and the chat context; the fastest route goes
first (a main brain on an API key, otherwise an API key on the machine, with the main brain's
CLI last); a reply that is not a rewrite (it answers the question, runs much longer, is empty)
or a failure falls through to the quick API and then to the rules; results are cached;
POST /stt/fix with `final` runs the rewrite and never errors; main.py runs the main brain in a
tool-less sandbox; the Whisper prompt ends with "Naota".

2026-11-12 (owner report, iPad, English speaker): an English dictation came back translated into
Vietnamese. Pinned: the prompt says to keep the language and flags a sentence that is not
Vietnamese; a rewrite that turned such a sentence into Vietnamese is refused and the next model
is tried, and with none left the words stay as heard; Vietnamese sounds turned back into
English remain allowed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import unicodedata

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-rewrite-'))

import main  # noqa: E402
import nghe_sua  # noqa: E402
import transcript_fix  # noqa: E402
import voice_ear  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


HEARD = 'ok anh vừa thêm cross rồi groq và test thử xem natra đã nghe được chưa'
MEANT = 'Ok anh vừa thêm cả Groq rồi, test thử xem NAOTA đã nghe được chưa.'
SHORT_HEARD = 'kiểm tra giúp anh natra đã nghe được chưa'
SHORT_MEANT = 'Kiểm tra giúp anh Naota đã nghe được chưa.'
CLI_WITH_GROQ = {'model': {'main': {'provider': 'anthropic-cli'}, 'groq_api_key': 'gk'}}

prompts_seen = []  # prompts the fake main brain received
call_order = []  # which model was asked, in order


def use(ask, quick):
    """Install the fake main brain and the fake quick-API caller (None disables it)."""
    transcript_fix._ASK = ask
    transcript_fix._ask_quick_api = quick


def rewrite(cfg, text, context=None):
    """One uncached rewrite."""
    transcript_fix._rewrite_cache.clear()
    return asyncio.run(transcript_fix.rewrite_transcript(cfg, text, context))


def rewrite_in_order(cfg, text):
    call_order.clear()
    return rewrite(cfg, text)


original_ask = transcript_fix._ASK
original_quick = transcript_fix._ask_quick_api

# ---- main.py hands the job to the main brain ----
check('main.py wires the main brain into the rewrite', original_ask is main._transcript_rewrite_ask)
main_source = open(os.path.join(SERVER, 'main.py'), encoding='utf-8').read()
ask_body = main_source[
    main_source.index('async def _transcript_rewrite_ask') : main_source.index(
        'transcript_fix.wire(ask=_transcript_rewrite_ask)'
    )
]
check(
    'the rewrite runs on the MAIN brain (main_spec), not the background model',
    'spec=aux_engine.main_spec()' in ask_body,
)
check(
    'the rewrite runs in the no-tool sandbox, tools stripped',
    '_reply_policy_sandbox_engine(' in ask_body and 'aux_engine.strip_tools(' in ask_body,
)


# ---- what goes into the prompt ----
async def main_brain_rewrites(prompt):
    prompts_seen.append(prompt)
    return MEANT


use(main_brain_rewrites, None)
outcome = rewrite({}, HEARD, ['Anh vừa thêm khoá Groq ở trang Models', 'Dạ em thấy rồi'])
check(
    "the main brain's rewrite is the answer",
    outcome == {'text': MEANT, 'source': 'main', 'ai': True},
)
last_prompt = prompts_seen[-1]
check(
    'prompt carries the heard sentence inside its tags',
    '<cau_may_chep>\n' + HEARD + '\n</cau_may_chep>' in last_prompt,
)
check(
    'prompt carries the chat context',
    'Anh vừa thêm khoá Groq ở trang Models' in last_prompt and 'Dạ em thấy rồi' in last_prompt,
)
check(
    'prompt carries the vocabulary (Naota, AI terms)',
    'Naota' in last_prompt and 'Groq' in last_prompt and 'Claude' in last_prompt,
)
check(
    'prompt asks for a rewrite of every mishearing, not a word list',
    'kể cả những từ không có trong danh sách' in last_prompt,
)
check('prompt forbids answering the sentence', 'KHÔNG trả lời' in transcript_fix.REWRITE_SYSTEM)

# The cache: the same sentence with the same context asks the model once.
prompts_seen.clear()
transcript_fix._rewrite_cache.clear()
for _ in range(2):
    asyncio.run(transcript_fix.rewrite_transcript({}, HEARD, ['a']))
check('the same sentence and context ask the model once', len(prompts_seen) == 1)


# ---- replies that are not a rewrite fall through ----
async def main_brain_answers_instead(prompt):
    return (
        'Dạ, em đã kiểm tra rồi ạ. NAOTA đang nghe tốt, khoá Groq đã được nhận, anh có thể thử nói '
        'một câu dài hơn để em xem lại độ chính xác của phần chép lời, và nếu cần em sẽ hướng dẫn '
        'anh cách bật thêm tai nghe.'
    )


use(main_brain_answers_instead, None)
outcome = rewrite({}, SHORT_HEARD)
check(
    'a model that ANSWERS instead of rewriting: the rules are kept',
    outcome['source'] == 'rules' and not outcome['ai'],
)


async def main_brain_fails(prompt):
    raise RuntimeError('signed out')


quick_picks = []


async def quick_api_rewrites(pick, prompt, sentence):
    quick_picks.append(pick[0])
    return SHORT_MEANT


use(main_brain_fails, quick_api_rewrites)
outcome = rewrite({'model': {'groq_api_key': 'gk'}}, SHORT_HEARD)
check(
    'Groq key with a CLI main brain: Groq rewrites',
    outcome['source'] == 'groq' and quick_picks == ['groq'] and outcome['text'] == SHORT_MEANT,
)
outcome = rewrite({}, 'kiểm tra giúp anh nauta os đã nghe được chưa')
check(
    'no model at all: the word rules still run (Nauta OS -> NAOTA)',
    outcome['source'] == 'rules' and 'NAOTA' in outcome['text'],
)


# ---- the fastest route first ("làm nhanh trước") ----
async def main_brain_ok(prompt):
    call_order.append('main')
    return SHORT_MEANT


async def quick_api_ok(pick, prompt, sentence):
    call_order.append(pick[0])
    return SHORT_MEANT


async def quick_api_down(pick, prompt, sentence):
    call_order.append(pick[0])
    raise RuntimeError('down')


use(main_brain_ok, quick_api_ok)
outcome = rewrite_in_order(CLI_WITH_GROQ, SHORT_HEARD)
check(
    'main brain is a CLI and Groq has a key: Groq rewrites, the CLI is never started',
    call_order == ['groq'] and outcome['source'] == 'groq',
)
outcome = rewrite_in_order(
    {'model': {'main': {'provider': 'openai-oauth'}, 'gemini_api_key': 'g'}}, SHORT_HEARD
)
check(
    'main brain is Codex, only a Gemini key: Gemini rewrites',
    call_order == ['gemini'] and outcome['source'] == 'gemini',
)
use(main_brain_ok, quick_api_down)
outcome = rewrite_in_order(CLI_WITH_GROQ, SHORT_HEARD)
check(
    "the quick key fails: the main brain's CLI is the last resort",
    call_order == ['groq', 'main'] and outcome['source'] == 'main',
)
use(main_brain_ok, quick_api_ok)
outcome = rewrite_in_order({'model': {'main': {'provider': 'anthropic-cli'}}}, SHORT_HEARD)
check(
    'a CLI and no API key at all: the main brain still rewrites',
    call_order == ['main'] and outcome['source'] == 'main',
)
api_main_with_groq = {
    'model': {
        'main': {'provider': 'openrouter', 'model': 'x'},
        'openrouter_key': 'ok',
        'groq_api_key': 'gk',
    }
}
outcome = rewrite_in_order(api_main_with_groq, SHORT_HEARD)
check(
    'main brain is an API key: it goes first, even with a Groq key',
    call_order == ['main'] and outcome['source'] == 'main',
)
check(
    'quick pick: Groq, then the background API, then any key',
    transcript_fix.pick_quick_api({'model': {'deepseek_api_key': 'd'}})[0] == 'deepseek'
    and transcript_fix.pick_quick_api({'model': {}}) is None,
)
CLI_PROVIDERS = ('anthropic-cli', 'openai-oauth', 'grok-cli', 'antigravity-cli')
check(
    'main_is_cli: Claude Code, Codex, Grok, Antigravity are CLIs; OpenRouter is not',
    all(
        transcript_fix.main_is_cli({'model': {'main': {'provider': provider}}})
        for provider in CLI_PROVIDERS
    )
    and not transcript_fix.main_is_cli({'model': {'main': {'provider': 'openrouter'}}}),
)

# ---- a sentence comes back in the language it was spoken in (2026-11-12) ----
EN_HEARD = (
    'but every time i read the first time then i press stop and after that i continue reading '
    'the second time i read even though i speak in english it automatically translates into '
    'vietnamese'
)
EN_MEANT = (
    'But every time I read the first time, then I press stop, and after that I continue reading, '
    'the second time I read, even though I speak in English, it automatically translates into '
    'Vietnamese.'
)
VI_TRANSLATED = (
    'Nhưng mỗi lần tôi đọc lần đầu, rồi tôi bấm dừng, và sau đó tôi tiếp tục đọc, thì lần thứ hai '
    'tôi đọc, mặc dù tôi nói bằng tiếng Anh, nó tự động dịch sang tiếng Việt.'
)


async def main_brain_translates(prompt):
    call_order.append('main')
    return VI_TRANSLATED


async def main_brain_keeps_english(prompt):
    call_order.append('main')
    return EN_MEANT


async def quick_api_translates(pick, prompt, sentence):
    call_order.append(pick[0])
    return VI_TRANSLATED


check(
    'the translation would have passed the size check alone',
    transcript_fix.is_safe_rewrite(EN_HEARD, VI_TRANSLATED),
)
use(main_brain_translates, None)
outcome = rewrite_in_order({}, EN_HEARD)
check(
    'English heard, the model answers in Vietnamese: refused, the words stay as heard',
    outcome == {'text': EN_HEARD, 'source': 'rules', 'ai': False},
)
use(main_brain_translates, quick_api_translates)
outcome = rewrite_in_order(CLI_WITH_GROQ, EN_HEARD)
check(
    'the quick key translates: the main brain is tried next, and refused too',
    call_order == ['groq', 'main'] and outcome['text'] == EN_HEARD and outcome['source'] == 'rules',
)
use(main_brain_keeps_english, quick_api_translates)
outcome = rewrite_in_order(CLI_WITH_GROQ, EN_HEARD)
check(
    "the quick key translates, the main brain keeps English: the main brain's sentence",
    call_order == ['groq', 'main'] and outcome == {'text': EN_MEANT, 'source': 'main', 'ai': True},
)

use(main_brain_rewrites, quick_api_translates)
prompts_seen.clear()
rewrite({}, EN_HEARD)
english_prompt = prompts_seen[-1]
note = transcript_fix.KEEP_LANGUAGE_NOTE
check(
    'prompt: a sentence that is not Vietnamese is marked right above it',
    note in english_prompt
    and english_prompt.index(note) < english_prompt.index('<cau_may_chep>')
    and '<cau_may_chep>' not in english_prompt[: english_prompt.index(note)],
)
prompts_seen.clear()
rewrite({}, HEARD)
check('prompt: a Vietnamese sentence gets no such mark', note not in prompts_seen[-1])
check(
    'prompt: the rules name the language, whatever language they are written in',
    'bằng đúng ngôn ngữ đó' in transcript_fix.REWRITE_RULES
    and 'KHÔNG dịch' in transcript_fix.REWRITE_SYSTEM
    and 'thường là tiếng Việt' not in transcript_fix.REWRITE_SYSTEM,
)

same_language = transcript_fix.keeps_language
VI_PROBLEM = 'Tôi không biết vì sao có vấn đề này.'
check('keeps_language: English fixed in English', same_language(EN_HEARD, EN_MEANT))
check(
    'keeps_language: English turned into Vietnamese is a translation',
    not same_language(EN_HEARD, VI_TRANSLATED),
)
check(
    'keeps_language: a short English sentence too',
    not same_language('thank you very much', 'Cảm ơn rất nhiều.'),
)
check(
    'keeps_language: German and Japanese count as not Vietnamese',
    not same_language('ich weiß nicht warum es dieses Problem gibt', VI_PROBLEM)
    and not same_language('なぜこの問題があるのか分かりません', VI_PROBLEM),
)
check('keeps_language: Vietnamese fixed in Vietnamese', same_language(HEARD, MEANT))
check(
    'keeps_language: Vietnamese with few marked words is still Vietnamese',
    same_language('cho tôi xem doanh thu hôm nay', 'Cho tôi xem doanh thu hôm nay của cửa hàng.')
    and not transcript_fix.not_vietnamese('cho tôi xem doanh thu hôm nay'),
)
check(
    'keeps_language: Vietnamese sounds turned back into English stay allowed',
    same_language('mở lót code giúp anh', 'Open Claude Code for me.'),
)
check(
    'keeps_language: an English sentence may gain a Vietnamese name',
    same_language(
        'send this report to quy and mister nguyen please',
        'Send this report to Quý and Mr. Nguyễn, please.',
    ),
)
check(
    'keeps_language: letters written as base plus combining marks count the same',
    not same_language('thank you very much', unicodedata.normalize('NFD', 'Cảm ơn rất nhiều.')),
)


async def main_brain_wraps_answer(prompt):
    return 'Câu đã viết lại: "Mở trang Models giúp anh."'


use(main_brain_wraps_answer, quick_api_translates)
outcome = rewrite({}, 'mở trang mo đồ giúp anh')
check(
    'a lead-in and quotes around the answer are removed',
    outcome['text'] == 'Mở trang Models giúp anh.',
)

check(
    'is_safe_rewrite: empty is not a rewrite', not transcript_fix.is_safe_rewrite('một hai ba', '')
)
check(
    'is_safe_rewrite: a fixed sentence of the same size is',
    transcript_fix.is_safe_rewrite(HEARD, MEANT),
)
check(
    'is_safe_rewrite: a sentence cut to a third is not',
    not transcript_fix.is_safe_rewrite('một hai ba bốn năm sáu bảy tám chín mười', 'một hai'),
)

# ---- the HTTP route ----
transcript_fix._ASK = main_brain_rewrites
response = client.post('/stt/fix', json={'text': HEARD, 'final': True, 'context': ['x'] * 20})
check(
    'POST /stt/fix final: the rewrite',
    response.status_code == 200
    and response.json().get('ok')
    and response.json().get('text') == MEANT,
)
use(main_brain_fails, original_quick)
response = client.post('/stt/fix', json={'text': 'natra', 'final': True, 'context': 'not a list'})
check(
    'POST /stt/fix final: a failing brain and odd context still answer ok',
    response.status_code == 200 and response.json().get('ok'),
)

transcript_fix._ASK = original_ask

# ---- the Whisper prompt keeps the assistant's name right next to the audio ----
original_labels = voice_ear._mcp_labels
voice_ear._mcp_labels = lambda: ['Kết nối số %d rất dài tên tiếng Việt' % i for i in range(80)]
hint_words = voice_ear.vocab({})
voice_ear._mcp_labels = original_labels
check(
    'vocab: the connections come first, Naota last (closest to the audio)',
    hint_words[-1] == 'Naota',
)
whisper_prompt = nghe_sua.goi_y_whisper(hint_words)
check(
    'Whisper prompt: within the length cap and still ending with Naota',
    len(whisper_prompt) <= nghe_sua.MAX_GOI_Y and whisper_prompt.endswith('Naota.'),
)

if failures:
    print(f'\nFAIL - {len(failures)} check(s)')
    raise SystemExit(1)
print('\nOK - transcript_rewrite: all pass')
