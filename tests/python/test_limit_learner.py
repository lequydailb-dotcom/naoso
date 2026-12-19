"""Learning a model's token limits from the provider's own error messages.

Run with `python tests/run.py limit_learner`.

The earlier design needed an operator to enter every model's limit up front, so only providers
someone had looked up and typed in were protected. Yet the error message already holds the most
exact figure there is, stated by the provider, for that account, at that moment.

The guard that matters most: a passing overload must NEVER be taken for a size error. That would
shrink the prompt for nothing while the real problem sits with the provider.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-limit-'))

import limit_learner  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def close_to(value, target):
    return abs(value - target) < 0.01


def message_size(messages):
    return sum(len(str(message['content'])) for message in messages)


# Copied from the screen when it blocked Naota for real: this one request is too large.
GROQ_TOO_LARGE = (
    '{"error":{"message":"Request too large for model `llama-3.3-70b-versatile` in '
    'organization `org_01abcdefghijklmnopqrstuvwx` service tier `on_demand` on tokens '
    'per minute (TPM): Limit 12000, Requested 15447, please reduce your message size '
    'and try again."}}'
)
# Met after the 413 form was handled: this request (4701) fits, but earlier ones used 8812 of
# the window. Shrinking barely helps here; the right move is to WAIT, and the provider says
# for how long.
GROQ_WINDOW_FULL = (
    '{"error":{"message":"Rate limit reached for model `llama-3.3-70b-versatile` in '
    'organization `org_01abcdefghijklmnopqrstuvwx` service tier `on_demand` on tokens '
    'per minute (TPM): Limit 12000, Used 8812, Requested 4701. Please try again in '
    '7.564999999s. Need more tokens? Upgrade to Dev Tier today"}}'
)
CURRENT_QUESTION = 'CÂU HỎI HIỆN TẠI'


def groq_notices():
    too_large = limit_learner.parse_limit_error(413, GROQ_TOO_LARGE)
    check('Groq 413: nhận ra là lỗi vượt hạn mức', too_large is not None)
    check('Groq 413: rút đúng hạn mức 12000', too_large and too_large.limit == 12000)
    check('Groq 413: rút đúng số đã xin 15447', too_large and too_large.requested == 15447)
    check('Groq 413: phân loại đúng là TPM', too_large and too_large.kind == 'tpm')

    full = limit_learner.parse_limit_error(429, GROQ_WINDOW_FULL)
    check('Groq 429: nhận ra (mẫu cũ đòi Requested ngay sau Limit nên trượt)', full is not None)
    check('Groq 429: rút đúng hạn mức', full and full.limit == 12000)
    check('Groq 429: rút đúng phần ĐÃ dùng', full and full.used == 8812)
    check('Groq 429: rút đúng phần vừa xin', full and full.requested == 4701)
    check(
        'Groq 429: biết đây là CỬA SỔ ĐẦY, không phải lượt này quá to',
        full and full.window_full is True,
    )
    check('Groq 429: đọc được số giây cần chờ', full and close_to(full.retry_after, 7.565))

    # The other way round: 413 means this request is too big, not a full window, so shrink it.
    again = limit_learner.parse_limit_error(413, GROQ_TOO_LARGE)
    check('Groq 413: KHÔNG bị nhầm thành cửa sổ đầy', again and again.window_full is False)


def retry_after_parsing():
    wait = limit_learner.parse_retry_after
    check("đọc 'try again in 7.5s'", close_to(wait('try again in 7.5s'), 7.5))
    check('đọc đơn vị ms', close_to(wait('try again in 500ms'), 0.5))
    check('đọc đơn vị phút', close_to(wait('try again in 2m'), 120.0))
    check('không nói thì trả 0', wait('some other error') == 0.0)
    check('chờ quá lâu bị kẹp trần', wait('try again in 9999s') <= 300.0)


def other_providers():
    parse = limit_learner.parse_limit_error
    openai = parse(
        400,
        "This model's maximum context length is 8192 tokens, however you requested 9000 tokens.",
    )
    check(
        'OpenAI: rút đúng cửa sổ ngữ cảnh',
        openai and openai.limit == 8192 and openai.requested == 9000,
    )
    check('OpenAI: phân loại là context', openai and openai.kind == 'context')

    # Anthropic puts the two numbers the other way round; reading them in order would learn
    # the wrong limit perfectly.
    anthropic = parse(400, 'prompt is too long: 210000 tokens > 200000 maximum')
    check('Anthropic: thứ tự ngược vẫn rút ĐÚNG hạn mức', anthropic and anthropic.limit == 200000)
    check('Anthropic: và đúng số đã xin', anthropic and anthropic.requested == 210000)

    gemini = parse(
        400, 'The input token count (12345) exceeds the maximum number of tokens allowed (8192).'
    )
    check(
        'Gemini: thứ tự ngược vẫn rút đúng',
        gemini and gemini.limit == 8192 and gemini.requested == 12345,
    )


def other_errors_are_not_size_errors():
    parse = limit_learner.parse_limit_error
    check(
        'quá tải tạm thời KHÔNG phải lỗi kích thước',
        parse(503, 'The model is overloaded, please try again later') is None,
    )
    # A call-rate block is real and is recognised, but must never be labelled a size problem:
    # the two need opposite remedies (wait versus shrink).
    rate = parse(429, 'Too many requests, try again in 20s')
    check('chặn nhịp gọi được nhận ra', rate is not None and rate.kind == 'rate')
    check(
        'CANARY: chặn nhịp KHÔNG bị gán nhãn lỗi kích thước',
        rate is not None and rate.kind != 'context' and limit_learner.shrink_target(rate) == 0,
    )
    check(
        'và việc cần làm là CHỜ, không phải co nhỏ',
        rate is not None and rate.remedy == 'wait' and rate.retry_after == 20.0,
    )
    check('lỗi xác thực không phải lỗi kích thước', parse(401, 'Invalid API key provided') is None)
    check('body rỗng → None', parse(400, '') is None)
    check('body None → None', parse(400, None) is None)
    check(
        "chữ 'limit' trơ trọi không đủ để đoán số",
        parse(400, 'You have reached your limit for today') is None,
    )
    # A size error with no numbers must still be recognised: the caller needs to know the cure
    # is "shrink the prompt", not "wait and retry".
    bare = parse(413, 'Request too large. Please shorten your input.')
    check('nhận ra lỗi kích thước dù không rút được số', bare is not None and bare.limit == 0)


def remembering_and_forgetting():
    learned = limit_learner.learned
    limit_learner.reset()
    check('chưa học gì → None', learned('groq', 'llama-3.3') is None)
    limit_learner.remember(
        'groq', 'llama-3.3', limit_learner.LimitFact('tpm', 12000, 15447, 'groq_tpm'), now=1000.0
    )
    check('nhớ được', (learned('groq', 'llama-3.3', now=1100.0) or None) is not None)
    check('nhớ đúng số', learned('groq', 'llama-3.3', now=1100.0).limit == 12000)
    check(
        'provider không phân biệt hoa thường', learned('GROQ', 'llama-3.3', now=1100.0) is not None
    )
    check('model khác thì chưa biết', learned('groq', 'model-khac', now=1100.0) is None)
    expired_at = 1000.0 + limit_learner.LEARNED_TTL_SECONDS + 1
    check(
        'quá hạn thì quên, không tự khoá vào số cũ',
        learned('groq', 'llama-3.3', now=expired_at) is None,
    )
    limit_learner.remember(
        'groq', 'x', limit_learner.LimitFact('context', 0, 0, 'unparsed_size_error'), now=1000.0
    )
    check(
        'fact không có số thì KHÔNG nhớ (đừng bịa hạn mức 0)',
        learned('groq', 'x', now=1000.0) is None,
    )
    check(
        'snapshot nêu hạn mức đã học',
        limit_learner.snapshot(now=1100.0).get('groq|llama-3.3', {}).get('limit') == 12000,
    )


def shrink_targets():
    target = limit_learner.shrink_target(limit_learner.LimitFact('tpm', 12000, 15447, 'groq_tpm'))
    check('mục tiêu co lại thấp hơn hạn mức', 0 < target < 12000)
    check('nhưng không co xuống mức vô dụng', target > 3000)
    check(
        'không biết hạn mức thì trả 0, KHÔNG đoán bừa',
        limit_learner.shrink_target(limit_learner.LimitFact('context', 0, 0, 'x')) == 0,
    )
    check('shrink_target(None) không nổ', limit_learner.shrink_target(None) == 0)


def shrinking_the_conversation(main):
    conversation = [{'role': 'system', 'content': 'PROMPT LÕI ' * 500}]
    for turn in (1, 2):
        conversation.append({'role': 'user', 'content': f'câu hỏi cũ {turn}'})
        conversation.append({'role': 'assistant', 'content': f'trả lời cũ {turn}'})
    conversation.append({'role': 'user', 'content': CURRENT_QUESTION})

    shrunk = main._shrink_messages(conversation, 4000)
    check('co lại: giữ prompt lõi', any(message['role'] == 'system' for message in shrunk))
    check('co lại: KHÔNG bao giờ bỏ câu hỏi hiện tại', shrunk[-1]['content'] == CURRENT_QUESTION)
    check(
        'co lại: bỏ hết lịch sử cũ',
        not any('cũ' in str(message.get('content')) for message in shrunk),
    )
    check('co lại: nhỏ đi thật', message_size(shrunk) < message_size(conversation))

    # With no known limit it can still shrink, because dropping history is always safe.
    unknown_limit = main._shrink_messages(conversation, 0)
    check('không biết hạn mức: vẫn bỏ lịch sử', len(unknown_limit) == 2)
    check('không biết hạn mức: vẫn giữ câu hỏi', unknown_limit[-1]['content'] == CURRENT_QUESTION)

    # A limit so tight that even the core prompt has to be cut.
    tight = main._shrink_messages(conversation, 400)
    system = next(message for message in tight if message['role'] == 'system')
    check('hạn mức siết: cắt cả đuôi prompt lõi', 'rút gọn' in system['content'])
    check('hạn mức siết: vẫn giữ câu hỏi hiện tại', tight[-1]['content'] == CURRENT_QUESTION)
    check('danh sách rỗng không nổ', main._shrink_messages([], 100) == [])

    # When it is still too big after shrinking, the notice must give the real numbers.
    notice = main._limit_autoshrink_message(
        'groq', 'llama-3.3', {'limit': 12000, 'requested': 15447, 'kind': 'tpm'}
    )
    check('báo lỗi cuối: nêu hạn mức thật', '12,000' in notice)
    check('báo lỗi cuối: nêu số đã cần', '15,447' in notice)
    check('báo lỗi cuối: nói rõ đã tự thử lại', 'thử lại' in notice)


def http_failure_lines_without_learning(engine_lines):
    """Line numbers where an HTTP error is reported but no limit is learned within 14 lines."""
    missing = []
    for index, line in enumerate(engine_lines):
        if 'status_code != 200' not in line:
            continue
        window = '\n'.join(engine_lines[index : index + 14])
        reports_error = (
            '"type": "error"' in window
            or "'type': 'error'" in window
            or '_http_failure_events(' in window
        )
        learns = 'parse_limit_error' in window or '_http_failure_events(' in window
        if reports_error and not learns:
            missing.append(index + 1)
    return missing


def every_provider_path_learns(engine_py):
    # This bug was real: the first version patched only the plain stream functions, while the
    # actual Groq path goes through _cc_tool_loop (Naota always has builtin tools). The code
    # was right, the tests were green, and it never ran. So every spot that reports an error
    # by status_code must learn the limit right there.
    missing = http_failure_lines_without_learning(engine_py.split('\n'))
    check('mọi chỗ báo lỗi HTTP đều học hạn mức, không sót đường nào', not missing)
    if missing:
        print('     dòng thiếu:', missing)
    check(
        'rào này có ý nghĩa (tìm được nhiều đường thật)', engine_py.count('parse_limit_error') >= 4
    )


def waiting_out_a_full_window(engine_py):
    # _cc_tool_loop had no retry at all, so a 429 was the end. This is the bug met after the
    # 413 fix: the request was down to 4701 (it fits) but 8812 of the window had not yet aged.
    check('vòng gọi tool có nhánh chờ cửa sổ hạn mức', 'waited_for_window' in engine_py)
    # The guard asks the fact what to do (remedy) instead of guessing from the three numbers.
    # Guarding on window_full only fits token counting: a spent requests-per-minute budget
    # also needs a wait but its numbers say something else. With the wrong guard the wait
    # either never runs or also runs for "this request is too big", which waiting cannot fix.
    check(
        'nhánh chờ gác trên VIỆC CẦN LÀM, không suy từ ba con số',
        "fact.remedy == 'wait' and fact.retry_after" in engine_py,
    )
    fact = limit_learner.LimitFact
    check(
        'và remedy phân biệt được bốn chiều siết của cùng một nhà cung cấp',
        {
            fact('tpm', 12000, 21446, 't').remedy,
            fact('tpm', 12000, 4701, 't', used=8812).remedy,
            fact('rpd', 14400, 1, 't', used=14400).remedy,
        }
        == {'shrink', 'wait', 'wait_long'},
    )
    check('thật sự có ngủ chờ rồi thử lại', 'await asyncio.sleep(fact.retry_after' in engine_py)
    check(
        'có trần thời gian chờ, không treo vô hạn',
        'fact.retry_after <= _WINDOW_WAIT_MAX' in engine_py,
    )
    check('chỉ chờ MỘT lần mỗi lượt, không chờ chồng', 'not waited_for_window' in engine_py)


def plan_limit_wordings():
    parse = limit_learner.parse_subscription_limit
    dominates = limit_learner.subscription_dominates
    # What Claude Code prints once the plan's extra usage is gone as well.
    extra_spent = "You're out of extra usage · resets 3pm (UTC)"
    extra = parse(extra_spent, engine_hint='claude-code')
    check(
        "'out of extra usage' is a plan limit, with its reset time",
        bool(extra) and extra.engine == 'claude-code' and extra.reset_epoch > 0,
    )
    check('and it dominates when it is the whole output', dominates(extra_spent))

    # The monthly extra-usage cap ran out too; a customer chatbot once sent this to a customer.
    spend_cap = (
        "You've hit your monthly spend limit · raise it at "
        'https://claude.ai/settings/usage?from=cc_cli_limit_message · your 5-hour limit resets 7am (UTC)'
    )
    spend = parse(spend_cap, engine_hint='claude-code')
    check(
        "'monthly spend limit' is a plan limit, with its reset time",
        bool(spend)
        and spend.engine == 'claude-code'
        and spend.reset_epoch > 0
        and '7am' in spend.reset_text,
    )
    check('and it dominates when it is the whole output', dominates(spend_cap))
    check(
        'a curly apostrophe (You’ve) is read like a straight one',
        bool(parse('You\u2019ve hit your limit · resets 1:50am (Asia/Bangkok)'))
        and dominates(spend_cap.replace("'", '\u2019')),
    )
    check(
        "an ads account's spending limit is NOT Naota's plan running out",
        parse("You've reached your spending limit for this ad account.") is None
        and parse('Campaign paused: account spending limit reached') is None,
    )


groq_notices()
retry_after_parsing()
other_providers()
other_errors_are_not_size_errors()
remembering_and_forgetting()
shrink_targets()

import main  # noqa: E402

shrinking_the_conversation(main)
ENGINE_PY = (ROOT / 'server' / 'engine.py').read_text(encoding='utf-8')
every_provider_path_learns(ENGINE_PY)
waiting_out_a_full_window(ENGINE_PY)
plan_limit_wordings()

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_limit_learner: tất cả pass')
