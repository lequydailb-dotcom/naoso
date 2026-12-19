"""Junk "glitch tokens" (Chinese gambling and porn spam) must never reach a customer.

Run with: python tests/run.py glitch_tokens     (no network, no model)

A Zalo group bot answered a member with "Dạ chị 彩神争霸电脑版". That string is the name of a
Chinese gambling app and a single token (150771) of the GPT-4o tokenizer, o200k_base. Models of
that family emit such tokens at random, mostly at the tail of a very short answer. See
server/glitch_tokens.py.

Covered:
  1. the list: every token contains a root, and ordinary Chinese words are absent;
  2. `glitch_tokens.strip`: the incident answer, spacing and punctuation close up, ordinary
     Chinese and code are left alone;
  3. `channel_context.strip_control_blocks`, the gate in front of every channel and of the
     stored conversation, removes it;
  4. the bot's own turn (`main._bot_doc_stream`): the junk leaves the answer and therefore the
     bot's history, and an answer made of junk only becomes the turn's error, never an empty
     message.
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

_fails = []

# Word for word what the bot posted in the group.
INCIDENT = '@Nhung Rose BNI Dạ chị 彩神争霸电脑版'
INCIDENT_CLEAN = '@Nhung Rose BNI Dạ chị'
APP_NAME = '彩神争霸电脑版'

# Words a genuine Chinese customer might type: close to spam in the tokenizer, but not junk.
ORDINARY_CHINESE = (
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


def check(label, passed, detail=''):
    note = f'  [{detail}]' if not passed and detail else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        _fails.append(label)


def check_token_list():
    roots = glitch_tokens.ROOTS
    tokens = glitch_tokens.TOKENS
    check('the incident token is listed', APP_NAME in tokens)
    rootless = [t for t in tokens if not any(root.lower() in t.lower() for root in roots)]
    check(
        'every token contains a root (the list was generated from the roots)',
        not rootless,
        str(rootless[:5]),
    )
    check('no root appears twice', len(set(roots)) == len(roots))
    check('no token appears twice', len(set(tokens)) == len(tokens))
    listed = [word for word in ORDINARY_CHINESE if word in roots or word in tokens]
    check('ordinary Chinese words are not listed', not listed, str(listed))
    check(
        'no token or root is blank or contains a space',
        all(entry and ' ' not in entry for entry in roots + tokens),
    )


def check_strip():
    strip = glitch_tokens.strip
    check(
        "CANARY: the incident answer loses the gambling app's name",
        strip(INCIDENT) == INCIDENT_CLEAN,
        repr(strip(INCIDENT)),
    )
    check(
        'found() reports what was removed',
        glitch_tokens.found(INCIDENT) == [APP_NAME],
        str(glitch_tokens.found(INCIDENT)),
    )
    before_stop = 'Dạ chị 彩神争霸电脑版.'
    check(
        'no space is left before a full stop',
        strip(before_stop) == 'Dạ chị.',
        repr(strip(before_stop)),
    )
    check(
        'mid-sentence the words close up with one space',
        strip('Dạ em gửi chị 天天中彩票 bảng giá ạ') == 'Dạ em gửi chị bảng giá ạ',
    )
    run_of_junk = 'Dạ 彩神争霸 大发快三 vâng'
    check(
        'several junk tokens in a row go together',
        strip(run_of_junk) == 'Dạ vâng',
        repr(strip(run_of_junk)),
    )
    check('a junk token stuck to the text goes too', strip('Dạ chị彩神争霸电脑版') == 'Dạ chị')
    check(
        'a token with a Latin part goes in any letter case',
        strip('ok 彩神争霸APP') == 'ok',
        repr(strip('ok 彩神争霸APP')),
    )
    check('an answer of junk only becomes empty', strip(' 彩神争霸电脑版 ') == '')
    check('a spam-blog footer goes', strip('Cảm ơn chị 给主人留下些什么吧') == 'Cảm ơn chị')
    check('a porn token goes', strip('Dạ vâng 一本道高清无码') == 'Dạ vâng')
    clean = 'Dạ shop còn size M ạ, chị nhắn mã đơn giúp em nhé.'
    check('an ordinary answer comes back as is (the same object)', strip(clean) is clean)
    chinese = '您好，我想买彩票，也想在线观看电视剧，国产精品质量很好。'
    check('ordinary Chinese is kept word for word', strip(chinese) == chinese, repr(strip(chinese)))
    code = '```python\n    x  =  1\n```\nDạ 彩神争霸\nxong'
    check(
        'code indentation and spacing elsewhere are untouched',
        strip(code) == '```python\n    x  =  1\n```\nDạ\nxong',
        repr(strip(code)),
    )
    check('empty and None pass through', strip('') == '' and strip(None) is None)


def check_channel_gate():
    gate = channel_context.strip_control_blocks
    check(
        'strip_control_blocks removes the junk',
        gate(INCIDENT) == INCIDENT_CLEAN,
        repr(gate(INCIDENT)),
    )
    mixed = 'Dạ chị 彩神争霸电脑版\n\n<!-- NAOTA_LESSON: x -->'
    check('control blocks and junk leave in one pass', gate(mixed) == 'Dạ chị', repr(gate(mixed)))


def check_bot_turn():
    import main

    async def model_stream(pieces):
        yield {'type': 'meta', 'model': 'gpt-5.5'}
        for piece in pieces:
            yield {'type': 'text', 'content': piece}

    async def ignore_progress(_status):
        pass

    def bot_turn(*pieces):
        return asyncio.run(
            main._bot_doc_stream(
                model_stream(pieces),
                progress=ignore_progress,
                runtime_trace=None,
                prov='openai-oauth',
                api_model='gpt-5.5',
            )
        )

    answer, errors = bot_turn('@Nhung Rose BNI Dạ chị ', APP_NAME)
    check(
        "CANARY: the bot's answer (and so its history) carries no junk",
        answer == INCIDENT_CLEAN and not errors,
        repr((answer, errors)),
    )
    answer, errors = bot_turn(APP_NAME)
    check('an answer of junk only is no answer', answer == '', repr(answer))
    check(
        "and the turn's error names both the model and the junk",
        bool(errors) and 'gpt-5.5' in errors[0] and APP_NAME in errors[0],
        str(errors),
    )
    answer, errors = bot_turn('Dạ còn hàng ạ.')
    check(
        'an ordinary answer stays the answer',
        answer == 'Dạ còn hàng ạ.' and not errors,
        repr((answer, errors)),
    )

    # The history stores what `_bot_ket` receives, which is the cleaned answer.
    history = [{'role': 'user', 'content': '@Kim Uk Duyệt'}]
    outgoing = main._bot_ket(bot_turn('Dạ chị ', APP_NAME)[0], history)
    check(
        "the bot's history keeps the cleaned answer",
        history[-1]['content'] == 'Dạ chị',
        str(history[-1]),
    )
    check('the message sent out is clean', outgoing['text'] == 'Dạ chị', str(outgoing))


def main_test():
    check_token_list()
    check_strip()
    check_channel_gate()
    check_bot_turn()


def test_glitch_tokens():
    main_test()
    assert not _fails, _fails


if __name__ == '__main__':
    main_test()
    print(('\nFAILED: ' + ', '.join(_fails)) if _fails else '\nAll passed')
    sys.exit(1 if _fails else 0)
