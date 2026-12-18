"""The partner identity in a ChatGPT Live realtime request, checked without launching Codex.

What runs here is the real builder behind `thread/realtime/start`, not just the text formatter.
Whether the remote model actually obeys the prompt is outside what this can show.

    python tests/python/test_voice_persona_payload.py
"""

from _paths import ROOT, SERVER  # noqa: F401

import voice_live
import voice_persona


def check(label, condition):
    if not condition:
        raise AssertionError(label)
    print('ok  ' + label)


def no_app_server(*args, **kwargs):
    return None


PARTNER = 'Milo'
partner_block = voice_persona.identity_block(
    PARTNER,
    'Customer support assistant at ABC Company',
    'Be transparent that you are an AI assistant. Never claim to be human.',
    'Speak clearly and respectfully.',
)
partner_prompt = voice_persona.apply(voice_live.CHATGPT_LIVE_PROMPT, PARTNER, partner_block)


def check_prompt_text():
    check(
        'partner identity is at the very start of the voice prompt',
        partner_prompt.startswith('# Bạn là ai trong cuộc gọi này\n'),
    )
    persona_intro = partner_prompt.index('Bạn là **Milo**')
    generic_intro = partner_prompt.index('Bạn là Milo, một cộng sự')
    check(
        'agent is identified before the generic Naota instructions', persona_intro < generic_intro
    )
    check(
        'English self-identification survives prompt construction',
        'When asked in English "Who are you?"' in partner_prompt
        and "I'm Milo, an AI assistant working within NAOTA." in partner_prompt,
    )
    check('fictional academy role survives prompt construction', 'ABC Company' in partner_prompt)


def check_start_params():
    # Nothing is started: we only serialise the request that would be sent.
    provider = voice_live.ChatGPTLive(system=partner_prompt, app_server_getter=no_app_server)
    first = provider.start_params('fake-offer')
    check(
        'realtime/start sends the exact agent prompt to the provider',
        first['prompt'].startswith(partner_prompt + '\n\n') and first['version'] == 'v3',
    )
    check(
        'a second handshake preserves identity rather than falling back to ChatGPT',
        provider.start_params('reconnect-offer')['prompt'] == first['prompt'],
    )
    plain_provider = voice_live.ChatGPTLive(app_server_getter=no_app_server)
    plain_prompt = plain_provider.start_params('plain-offer')['prompt']
    check(
        'ordinary Naota call keeps the normal prompt',
        plain_prompt.startswith(voice_live.CHATGPT_LIVE_PROMPT + '\n\n'),
    )


class _FakeProvider:
    def __init__(self):
        self.system = voice_live.CHATGPT_LIVE_PROMPT


def check_memory_index():
    # A partner call must not carry the main Brain's memory index, which has nothing to do with
    # the partner; the partner's own instructions and memory already sit inside the persona.
    memory_passed = []
    real_factory = voice_live._make_provider

    def recording_factory(cfg, system, recognition_lang, memory_index):
        memory_passed.append(memory_index)
        return _FakeProvider()

    voice_live._make_provider = recording_factory
    try:
        voice_live.make_provider(
            {}, memory_index='Unrelated main Brain context', persona=(PARTNER, partner_block)
        )
        check('partner call excludes unrelated global Brain memory', memory_passed[-1] == '')
        voice_live.make_provider({}, memory_index='Normal Naota memory')
        check(
            'ordinary Naota call retains its global memory index',
            memory_passed[-1] == 'Normal Naota memory',
        )
    finally:
        voice_live._make_provider = real_factory


def check_second_agent():
    # Switching to another agent must not leak the first agent's identity into its role.
    other_block = voice_persona.identity_block('Nora', 'Travel support assistant at ABC Company')
    other_prompt = voice_persona.apply(voice_live.CHATGPT_LIVE_PROMPT, 'Nora', other_block)
    check(
        'new agent gets an independent prompt',
        'Nora' in other_prompt and 'Milo' not in other_prompt,
    )


check_prompt_text()
check_start_params()
check_memory_index()
check_second_agent()

print('PASS: outbound ChatGPT Live prompt assembly (not a real Live call)')
