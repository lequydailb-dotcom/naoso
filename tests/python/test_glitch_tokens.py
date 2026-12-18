"""Junk "glitch tokens" (Chinese gambling and porn spam) never reach a customer.

    python tests/run.py glitch_tokens     (no network, no model)

A Zalo group bot replied to a member with "Dạ chị 彩神争霸电脑版". That string is the name of a
Chinese gambling app and a single token (150771) of the GPT-4o tokenizer o200k_base. Models of
that family emit such tokens at random, mostly at the end of a very short answer. Background in
server/glitch_tokens.py.

Covered:
  1. the list itself: every token contains a root, and everyday Chinese words are not on it;
  2. `glitch_tokens.strip`: the incident answer, spacing and punctuation close up, everyday
     Chinese and code are left alone;
  3. `channel_context.strip_control_blocks`, the filter in front of every channel and the stored
     conversation, removes it;
  4. the bot's own turn (`main._bot_doc_stream`): the junk is dropped from the answer and hence
     from the bot's history, and an answer made only of junk becomes the turn's error, never an
     empty message.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-glitch-tokens-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_context  # noqa: E402
import glitch_tokens  # noqa: E402

_failures = []

# Word for word what the bot posted in the group.
INCIDENT = '@Nhung Rose BNI Dạ chị 彩神争霸电脑版'
INCIDENT_CLEAN = '@Nhung Rose BNI Dạ chị'
APP_NAME = '彩神争霸电脑版'

# Words a genuine Chinese-speaking customer might write. They sit near spam in the tokenizer but
# are not junk.
EVERYDAY_CHINESE = (
    '彩票',
    '中文字幕',
    '在线观看',
    '国产精品',
    '电脑版',
    '娱乐平台',
    '一区二区',
    '只有精品',
    '青青草',
    '王中王',
    '北京市',
    '双色球',
    '体育彩票',
)

# (label, input, expected output of strip)
STRIP_CASES = (
    ('before a full stop no space is left', f'Dạ chị {APP_NAME}.', 'Dạ chị.'),
    (
        'mid-sentence the words close up with one space',
        'Dạ em gửi chị 天天中彩票 bảng giá ạ',
        'Dạ em gửi chị bảng giá ạ',
    ),
    ('several junk tokens in a row go together', 'Dạ 彩神争霸 大发快三 vâng', 'Dạ vâng'),
    ('a junk token glued to the text goes too', f'Dạ chị{APP_NAME}', 'Dạ chị'),
    ('a token with a Latin part goes whatever the case', 'ok 彩神争霸APP', 'ok'),
    ('an answer of junk only becomes empty', f' {APP_NAME} ', ''),
    ('a spam-blog footer goes', 'Cảm ơn chị 给主人留下些什么吧', 'Cảm ơn chị'),
    ('a porn token goes', 'Dạ vâng 一本道高清无码', 'Dạ vâng'),
    (
        'ordinary Chinese stays word for word',
        '您好，我想买彩票，也想在线观看电视剧，国产精品质量很好。',
        '您好，我想买彩票，也想在线观看电视剧，国产精品质量很好。',
    ),
    (
        'code indentation and spacing elsewhere are untouched',
        '```python\n    x  =  1\n```\nDạ 彩神争霸\nxong',
        '```python\n    x  =  1\n```\nDạ\nxong',
    ),
)


def expect(name, cond, extra=''):
    detail = f'  [{extra}]' if not cond and extra else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        _failures.append(name)


def check_the_list():
    roots = glitch_tokens.ROOTS
    tokens = glitch_tokens.TOKENS
    expect('the incident token is on the list', APP_NAME in tokens)
    rootless = [token for token in tokens if not any(r.lower() in token.lower() for r in roots)]
    expect(
        'every token holds a root (the list was generated from the roots)',
        not rootless,
        str(rootless[:5]),
    )
    expect('no duplicate root', len(set(roots)) == len(roots))
    expect('no duplicate token', len(set(tokens)) == len(tokens))
    listed = [word for word in EVERYDAY_CHINESE if word in roots or word in tokens]
    expect('ordinary Chinese words are not on the list', not listed, str(listed))
    expect(
        'no token or root is blank or holds a space',
        all(entry and ' ' not in entry for entry in roots + tokens),
    )


def check_strip():
    strip = glitch_tokens.strip
    expect(
        "CANARY: the incident answer loses the gambling app's name",
        strip(INCIDENT) == INCIDENT_CLEAN,
        repr(strip(INCIDENT)),
    )
    removed = glitch_tokens.found(INCIDENT)
    expect('found() names what was removed', removed == [APP_NAME], str(removed))
    for label, raw, cleaned in STRIP_CASES:
        expect(label, strip(raw) == cleaned, repr(strip(raw)))
    plain = 'Dạ shop còn size M ạ, chị nhắn mã đơn giúp em nhé.'
    expect('an ordinary answer is returned as is (same object)', strip(plain) is plain)
    expect('empty and None pass through', strip('') == '' and strip(None) is None)


def check_channel_gate():
    gate = channel_context.strip_control_blocks
    expect(
        'strip_control_blocks removes the junk',
        gate(INCIDENT) == INCIDENT_CLEAN,
        repr(gate(INCIDENT)),
    )
    with_lesson = f'Dạ chị {APP_NAME}\n\n<!-- NAOTA_LESSON: x -->'
    expect(
        'control blocks and junk go in one pass',
        gate(with_lesson) == 'Dạ chị',
        repr(gate(with_lesson)),
    )


def check_bot_turn():
    import main

    async def model_stream(chunks):
        yield {'type': 'meta', 'model': 'gpt-5.5'}
        for chunk in chunks:
            yield {'type': 'text', 'content': chunk}

    async def ignore_progress(_status):
        pass

    def bot_answer(*chunks):
        """(answer, errors) of one bot turn whose model streams `chunks`."""
        return asyncio.run(
            main._bot_doc_stream(
                model_stream(chunks),
                progress=ignore_progress,
                runtime_trace=None,
                prov='openai-oauth',
                api_model='gpt-5.5',
            )
        )

    answer, errors = bot_answer('@Nhung Rose BNI Dạ chị ', APP_NAME)
    expect(
        "CANARY: the bot's answer (and so its history) has no junk",
        answer == INCIDENT_CLEAN and not errors,
        repr((answer, errors)),
    )
    answer, errors = bot_answer(APP_NAME)
    expect('an answer of junk only is no answer', answer == '', repr(answer))
    expect(
        "and the turn's error names the model and the junk",
        bool(errors) and 'gpt-5.5' in errors[0] and APP_NAME in errors[0],
        str(errors),
    )
    answer, errors = bot_answer('Dạ còn hàng ạ.')
    expect(
        'an ordinary answer stays the answer',
        answer == 'Dạ còn hàng ạ.' and not errors,
        repr((answer, errors)),
    )

    # The history stores whatever `_bot_ket` receives, which is the cleaned answer.
    history = [{'role': 'user', 'content': '@Kim Uk Duyệt'}]
    sent = main._bot_ket(bot_answer('Dạ chị ', APP_NAME)[0], history)
    expect(
        "the bot's history keeps the cleaned answer",
        history[-1]['content'] == 'Dạ chị',
        str(history[-1]),
    )
    expect('the message sent is clean', sent['text'] == 'Dạ chị', str(sent))


def main_test():
    check_the_list()
    check_strip()
    check_channel_gate()
    check_bot_turn()


def test_glitch_tokens():
    main_test()
    assert not _failures, _failures


if __name__ == '__main__':
    main_test()
    print(('\nFAILED: ' + ', '.join(_failures)) if _failures else '\nAll passed')
    sys.exit(1 if _failures else 0)
