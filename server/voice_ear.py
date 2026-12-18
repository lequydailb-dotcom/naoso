"""The re-listening ear: a multilingual model hears the recorded AUDIO before a dictated sentence
is written into the chat bubble.

Why it exists (voice-call-spec section 2, appendix A4): Chrome's Web Speech recognizer handles one
language at a time (vi-VN), so Vietnamese mixed with English comes out badly mangled. On the 20
mixed sentences of tools/stt_bench Chrome got 41% of the words wrong ("Mở dashboard Facebook ads"
came back as "Mở double Facebook add"). Fixing the text afterwards cannot recover a sentence whose
meaning is already gone ("John Smith về deadline" heard as "Dung biết về nick liên quân"), so a
model has to listen to the sound itself.

Two jobs live here:
  - PICKING the ear for a sentence (`select_ear`, `order`) from the `voice.ear` setting:
    auto | chatgpt | groq | openai | off (auto can also land on the Gemini ear).
  - Running an UPLOAD ear (`transcribe_upload`): the browser records the sentence and posts the
    file to /stt when it ends.

Every ear's text passes the same three guards:
  - `stt.loc_ao_giac`: Whisper invents YouTube outro lines out of silence or noise.
  - `stt.khop_ban_nhap`: text far from the browser's own draft loses to the draft. This catches an
    audio model answering with a whole unrelated sentence.
  - `nghe_sua.sua`: the assistant's misheard name is put right ("Nauta" becomes "Naota").
"""

from __future__ import annotations

import sys

import nghe_sua
import stt

# Accepted values of `voice.ear`. "auto" is the default and means "pick one for me, switched on":
# the machine can work out which ear is usable, so the owner is not made to choose.
CHOICES = ('auto', 'chatgpt', 'groq', 'openai', 'off')
DEFAULT = 'auto'

# The ears Naota can drive. Every one is kind "upload": the browser records the whole sentence and
# sends it to /stt once it ends. `key_field` names the Models page API key the ear needs; `plan` names
# the signed-in plan it uses instead of a key.
EARS = {
    # Dictation from the ChatGPT plan itself (stt.chatgpt_nghe), on the sign-in Naota already keeps.
    'chatgpt': {'label': 'ChatGPT plan', 'kind': 'upload', 'plan': 'openai-oauth'},
    'groq': {'label': 'Groq Whisper', 'kind': 'upload', 'key_field': 'groq_api_key'},
    # Without this entry a machine holding an OpenAI key but no Groq key had no ear, and mixed
    # sentences kept Chrome's version ("Claude Code" came out "lót code"). OpenAI's latest transcribe
    # model (picked in stt_models) keeps both languages, hence a label with no version in it.
    'openai': {'label': 'OpenAI transcribe', 'kind': 'upload', 'key_field': 'openai_api_key'},
    # A Gemini key can hear the dashboard mic as well (voice messages used it already through
    # stt.listen_any): a Gemini brain dictates with its own model, and a phone with only that key
    # records rather than trusting the browser recognizer. It is left out of CHOICES on purpose: auto
    # can pick it while the settings list stays unchanged.
    'gemini': {'label': 'Gemini', 'kind': 'upload', 'key_field': 'gemini_api_key'},
}

# Order used by auto when the main brain's vendor has no ear of its own, from the tools/stt_bench
# measurements (update it when new numbers come in). Groq leads because it is the measured one. The
# ChatGPT plan follows: it costs nothing past the plan already paid, unlike an OpenAI key billed by the
# minute. Gemini is last: a chat model asked to write the audio down is slower than a transcriber.
RANKING = ('groq', 'chatgpt', 'openai', 'gemini')

# Main brain provider (main._effective_main) -> that vendor's ear, so the ear follows the model in use
# with no setting (on ChatGPT, the ChatGPT plan's ear, and so on). Claude, Antigravity and Grok have
# no ear Naota can use on their plans: Claude's voice needs the login token Naota never reads, `agy`
# keeps its session in the OS keyring, and xAI sells speech to text as an API outside SuperGrok. Such
# brains keep their brain and get the best ear the machine offers.
BRAIN_EAR = {
    'openai-oauth': 'chatgpt',
    'groq': 'groq',
    'openai': 'openai',
    'gemini': 'gemini',
}

# Reason codes; the Settings page shows them through the i18n keys `settings.ear_reason_<code>`.
REASON_OFF = 'off'
REASON_CHOSEN = 'chosen'
REASON_CHOSEN_UNAVAILABLE = 'chosen_unavailable'
REASON_SAME_VENDOR = 'same_vendor'
REASON_BEST = 'best'
REASON_NONE = 'none'

# An ear that hears far fewer words than the browser probably dropped part of the sentence (the
# ChatGPT plan once returned 2 words for a 9-word draft). That ear gets one more try before the next
# ear or the draft wins.
SHORT_MIN_DRAFT_WORDS = 6


def _section(cfg: dict, name: str) -> dict:
    return (cfg or {}).get(name) or {}


def setting(cfg: dict) -> str:
    """The owner's choice in force: auto | chatgpt | groq | openai | off.

    The older `voice.stt_provider` key still counts when it says "groq", which was a real choice.
    Its "browser" value is ignored: the Settings page's Save button always sent that default along,
    so it never meant anything."""
    voice = _section(cfg, 'voice')
    chosen = voice.get('ear')
    if chosen in CHOICES:
        return chosen
    return 'groq' if voice.get('stt_provider') == 'groq' else DEFAULT


def _ear_ready(spec: dict, model_cfg: dict) -> bool:
    if spec.get('plan') == 'openai-oauth':
        login = model_cfg.get('openai_oauth') or {}
        return bool(login.get('access_token') or login.get('refresh_token'))
    field = spec.get('key_field')
    return bool(model_cfg.get(field)) if field else True


def availability(cfg: dict) -> dict:
    """{ear name: bool}: which ears could run right now with this config."""
    model_cfg = _section(cfg, 'model')
    return {name: _ear_ready(spec, model_cfg) for name, spec in EARS.items()}


def order(cfg: dict, brain_provider: str = '', choice: str = '') -> list:
    """All ears usable now, best first; one sentence walks this list until some ear hears it.

    With auto the main brain's own vendor leads (BRAIN_EAR), then RANKING. A chosen ear leads with
    the rest kept behind it, so one vendor being down does not lose the sentence. off gives nothing.
    `choice` beats the setting: voice messages pass "auto", because `voice.ear` = off only mutes
    re-listening for the dashboard mic, not for Telegram or Zalo."""
    if choice not in CHOICES:
        choice = setting(cfg)
    if choice == 'off':
        return []
    usable = availability(cfg)
    lead = BRAIN_EAR.get(brain_provider or '', '') if choice == 'auto' else choice
    picked: list = []
    for name in (lead, *RANKING):
        if name and usable.get(name) and name not in picked:
            picked.append(name)
    return picked


def _no_ear(choice: str, reason: str) -> dict:
    return {
        'provider': '',
        'kind': '',
        'label': '',
        'setting': choice,
        'reason': reason,
        'fallbacks': [],
    }


def select_ear(cfg: dict, brain_provider: str = '') -> dict:
    """The ear for a spoken sentence:

        {"provider": "chatgpt" | "groq" | "openai" | "", "kind": "upload" | "", "label": "...",
         "setting": "auto|...|off", "reason": "<reason code>", "fallbacks": [backup ears]}

    An empty provider means no ear: the browser's own text is used, as it was before ears."""
    choice = setting(cfg)
    lineup = order(cfg, brain_provider)
    if choice == 'off':
        return _no_ear(choice, REASON_OFF)
    explicit = choice != 'auto'
    if explicit and lineup[:1] != [choice]:
        return _no_ear(choice, REASON_CHOSEN_UNAVAILABLE)
    if not lineup:
        return _no_ear(choice, REASON_NONE)
    best = lineup[0]
    if explicit:
        why = REASON_CHOSEN
    elif best == BRAIN_EAR.get(brain_provider or ''):
        why = REASON_SAME_VENDOR
    else:
        why = REASON_BEST
    spec = EARS.get(best) or {}
    return {
        'provider': best,
        'kind': spec.get('kind', ''),
        'label': spec.get('label', ''),
        'setting': choice,
        'reason': why,
        'fallbacks': lineup[1:],
    }


async def chatgpt_creds() -> dict:
    """The ChatGPT plan's {"access_token", "account_id"}, refreshed when expired; {} if unconnected.

    `openai_oauth.valid_creds` can refresh over the network with a blocking call, hence the thread."""
    import asyncio

    try:
        import openai_oauth

        creds = await asyncio.to_thread(openai_oauth.valid_creds)
    except Exception:  # noqa: BLE001 - a broken sign-in costs one ear, never the sentence
        return {}
    return creds or {}


def _mcp_labels() -> list:
    """Names of the MCP connections in place ("Pancake POS", "Gmail"...), which people say aloud."""
    try:
        import mcp_store

        names = (str(conn.get('label') or '').strip() for conn in mcp_store.list_connections())
        return [name for name in names if name]
    except Exception:
        return []


def vocab(cfg: dict) -> list:
    """Words to prime the ear with: the assistant's name, the owner's own words
    (`nghe_sua.vocabulary`) and the MCP connection names. Priming only: they never feed the fuzzy
    fixer `nghe_sua.sua`, where many names would turn ordinary Vietnamese words into the wrong one."""
    # Owner words and the assistant's name are placed LAST, since Whisper only keeps the tail of its
    # prompt; thirty connections once pushed "Naota" out of it.
    owner_words = list(nghe_sua.vocabulary(cfg))
    taken = {word.lower() for word in owner_words}
    extra = []
    for label in _mcp_labels():
        folded = label.lower()
        if folded in taken:
            continue
        taken.add(folded)
        extra.append(label)
    space_left = max(0, nghe_sua.MAX_VOCABULARY - len(owner_words))
    return extra[:space_left] + owner_words[: nghe_sua.MAX_VOCABULARY]


def whisper_lang(lang: str):
    """Browser language code -> Whisper hint (the three values stt.groq_nghe understands).

    "auto" (the Multilingual choice of the listening language box) gives "" so Whisper detects it,
    "vi-VN" gives "vi", and an empty code gives None."""
    code = (lang or '').strip()
    if code.lower() == 'auto':
        return ''
    return code.split('-')[0].strip() or None


def _dropped_speech(draft: str, res: dict, text: str) -> bool:
    """Did the ear lose words the browser caught? Only judged on drafts of SHORT_MIN_DRAFT_WORDS
    words or more: true when the ear heard nothing, or fewer than half the draft's words."""
    draft_words = len(str(draft or '').split())
    if draft_words < SHORT_MIN_DRAFT_WORDS:
        return False
    if res.get('ok'):
        return 2 * len(str(text or '').split()) < draft_words
    return res.get('ly_do') == 'khong_nghe_ro'


def _offline_ear() -> list:
    """["local"] when the owner installed the offline Whisper, used as the chain's last ear (voice
    messages do likewise)."""
    try:
        import local_stt

        installed = local_stt.installed()
    except Exception:  # noqa: BLE001 - most machines have no offline ear
        return []
    return ['local'] if installed else []


def _fixed_text(res: dict, fixes) -> str:
    return nghe_sua.sua(res.get('text', ''), fixes) if res.get('ok') else ''


def _word_count(text: str) -> int:
    return len(text.split())


async def transcribe_upload(
    cfg: dict,
    data: bytes,
    filename: str = 'voice.webm',
    lang: str = '',
    draft: str = '',
    provider: str = 'groq',
    fallbacks=(),
) -> dict:
    """Run the upload ear on one recorded sentence. Same shape as the /stt route returns:

        {"ok": True, "text": "...", "model": "..."}
        {"ok": False, "text": "", "ly_do": "...", "model": "..."}

    With ok=False the browser keeps its Web Speech text, so the turn is not lost.

    `fallbacks` (from select_ear) are the ears tried next, in order, followed by the offline Whisper
    when installed and no draft exists. The next ear takes over when one fails in a way another may
    not (no sign-in, vendor down, file refused), when its text disagrees with the browser's draft,
    and when it heard nothing although the draft has words. An ear far shorter than the draft is
    asked a second time first. Silence without a draft stays silence."""
    fixes = nghe_sua.fix_vocabulary(cfg)
    hints = nghe_sua.goi_y_whisper(vocab(cfg))
    draft = str(draft or '').strip()
    fname = filename or 'voice.webm'
    hint_lang = whisper_lang(lang)
    chain = [provider, *(name for name in fallbacks or () if name != provider)]
    if not draft:
        # The offline Whisper may hold one global lock for minutes, far beyond the 45 s the browser
        # waits (after which it keeps its draft anyway). So it only joins when no draft exists, i.e.
        # the browser recognizer died and the recording is all that holds the sentence.
        chain.extend(name for name in _offline_ear() if name not in chain)

    async def listen(name: str) -> dict:
        return await _hear(cfg, name, data, fname, hint_lang, hints)

    res: dict = {}
    second_try_used = draft_disagreed = False
    for name in chain:
        res = await listen(name)
        text = _fixed_text(res, fixes)
        if not second_try_used and _dropped_speech(draft, res, text):
            second_try_used = True
            retry = await listen(name)
            retry_text = _fixed_text(retry, fixes)
            print(
                f'[stt] tai {name} hut cau ({_word_count(text)}/{_word_count(draft)}tu), nghe lai: '
                f'{_word_count(retry_text)}tu',
                file=sys.stderr,
            )
            if retry.get('ok') and _word_count(retry_text) > _word_count(text):
                res, text = retry, retry_text
        if not res.get('ok'):
            reason = res.get('ly_do')
            if reason not in stt._TRY_NEXT and not _dropped_speech(draft, res, text):
                break
            print(f'[stt] tai {name} hỏng ({reason}), thử tai kế tiếp', file=sys.stderr)
            continue
        if draft:
            # Only measurements go to the log (lengths, similarity), never what the owner said.
            agrees, word_sim, sound_sim = stt.khop_ban_nhap(draft, text)
            verdict = 'tai' if agrees else 'GIU NHAP'
            print(
                f'[stt] tai={name} audio={len(data) // 1024}KB nhap={_word_count(draft)}tu '
                f'tai={_word_count(text)}tu giong_tu={word_sim} giong_am={sound_sim} -> {verdict}',
                file=sys.stderr,
            )
            if not agrees:
                draft_disagreed = True
                continue
        return {'ok': True, 'text': text, 'ly_do': '', 'model': res.get('model', '')}
    model = res.get('model', '')
    if draft_disagreed:
        return {'ok': False, 'text': '', 'ly_do': 'lech_ban_nhap', 'model': model}
    return {'ok': False, 'text': res.get('text', ''), 'ly_do': res.get('ly_do', ''), 'model': model}


async def _hear(cfg: dict, name: str, data: bytes, filename: str, lang, hotwords: str) -> dict:
    """A single attempt with one ear; the result has the shape `stt.groq_nghe` returns."""
    if name == 'local':
        import local_stt

        return await local_stt.transcribe(data, filename, lang)
    keys = _section(cfg, 'model')
    if name == 'chatgpt':
        creds = await chatgpt_creds()
        token, account = creds.get('access_token') or '', creds.get('account_id') or ''
        return await stt.chatgpt_nghe(data, filename, token, account, lang, hotwords=hotwords)
    if name in ('openai', 'gemini'):
        hear = stt.openai_nghe if name == 'openai' else stt.gemini_nghe
        return await hear(
            data, filename, keys.get(f'{name}_api_key', ''), '', lang, hotwords=hotwords
        )
    model = _section(cfg, 'voice').get('stt_model') or ''
    return await stt.groq_nghe(
        data, filename, keys.get('groq_api_key', ''), model, lang, hotwords=hotwords
    )
