"""History summaries stay in the user's own language.

    python tests/run.py compaction_language     (no network: a fake api_stream)

The background summary of an API brain's long chat is re-injected ahead of every later turn. Its prompt is
Vietnamese, so before 1.114.0 an English-speaking user's summary could come out in Vietnamese (or in whatever
language Naota's replies drifted to) and pull the next answers along. The prompt now ends with a rule keyed on
the User lines only, quoting the user's latest typed words.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio

import compaction  # noqa: E402

fails = []


def check(name, ok, extra=None):
    print(('ok   ' if ok else 'FAIL ') + name + ('' if ok or extra is None else f'  [{extra}]'))
    if not ok:
        fails.append(name)


chunk = [
    {'role': 'user', 'content': 'How did the shop do last week?'},
    {'role': 'assistant', 'content': 'Tuần trước doanh thu 12 triệu.'},
    {
        'role': 'user',
        'content': '[FILE ĐANG MỞ trong trình sửa của Naota: notes.md]\nCompare it with the week before.',
    },
    {'role': 'user', 'content': 'And what about the ads budget?'},
    {'role': 'assistant', 'content': 'Ngân sách quảng cáo 2 triệu.'},
]
rule = compaction._language_rule(chunk)
check(
    "the rule keys on the User lines, not Naota's",
    "'User:'" in rule and 'KHÔNG theo' in rule and "'Naota:'" in rule,
)
check("the rule quotes the user's latest own words", 'And what about the ads budget?' in rule, rule)
check(
    "an app-prepended block is not taken as the user's words",
    'FILE ĐANG MỞ' not in compaction._language_rule(chunk[:3]),
    compaction._language_rule(chunk[:3]),
)
check('names, paths and code are not translated', 'không dịch' in rule)
check(
    'the sample is bounded',
    len(compaction._language_rule([{'role': 'user', 'content': 'x' * 5000}])) < 800,
)
check(
    'a segment with no user words falls back to its dominant language',
    'không có lời User' in compaction._language_rule([{'role': 'assistant', 'content': 'ok'}]),
)

SEEN = []


async def fake_stream(prov, api_key, model, messages, effort):
    SEEN.append(messages[0]['content'])
    yield {'type': 'text', 'content': '- Summary'}


asyncio.run(compaction._summarize('', chunk, 'p', 'k', 'm', fake_stream))
prompt = SEEN[-1]
check(
    'the summary prompt ends with the language rule',
    prompt.rstrip().endswith('>>>') and prompt.rstrip().endswith(rule.rstrip()),
    prompt[-200:],
)

if fails:
    raise SystemExit(f'\nFAIL - test_compaction_language: {len(fails)} failures')
print('\nOK - test_compaction_language: all pass')
