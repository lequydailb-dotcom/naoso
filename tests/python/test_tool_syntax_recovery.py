"""A weak model that invents its own tool-call syntax must not sink the whole chat turn.

    python tests/run.py tool_syntax_recovery

Seen for real on Groq llama-3.3-70b-versatile, which answered with a 400 whose body said
"tool_use_failed" and carried the made-up call in "failed_generation", e.g.
<function=naota_search_tools({"query": ...})</function> instead of proper JSON tool_calls.
The owner then got a broken JSON block followed by "(không có nội dung trả về)", which is far
worse than a plain answer given without tools.

Why it got more common: once the builtins moved into the lazy tool layer, naota_search_tools is
offered on every turn (it used to appear only past 40 MCP tools), so weak models trip on it often.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-toolsyn-'))

import engine  # noqa: E402
import limit_learner  # noqa: E402

failed_labels = []


def expect(label, passed):
    verdict = 'ok   ' if passed else 'FAIL '
    print(verdict + label)
    if not passed:
        failed_labels.append(label)


def is_slip(body):
    return engine._is_tool_syntax_failure(body)


def error_body(message):
    return '{"error":{"message":"%s"}}' % message


# Part 1: the exact body Groq sent back is recognised.
GROQ_SLIP = (
    '{"error":{"message":"Failed to call a function. Please adjust your prompt. '
    'See \'failed_generation\' for more details.","type":"invalid_request_error",'
    '"code":"tool_use_failed","failed_generation":"<function=naota_search_tools('
    '{\\"query\\": \\"nao dang duoc dung\\"}\\"</function>"}}'
)
expect('nhận ra lỗi model bịa cú pháp gọi tool', is_slip(GROQ_SLIP) is True)
expect('nhận ra qua mã code', is_slip('{"code":"tool_use_failed"}'))
expect('không phân biệt hoa thường', is_slip('TOOL_USE_FAILED'))

# Part 2: other 400s are left alone. Retrying them would only burn a request to get the same
# answer again.
expect(
    'model không tồn tại KHÔNG phải lỗi cú pháp tool',
    is_slip(error_body('model not found')) is False,
)
expect(
    'thiếu tham số KHÔNG phải lỗi cú pháp tool',
    is_slip(error_body('messages is required')) is False,
)
expect('sai khoá API KHÔNG phải lỗi cú pháp tool', is_slip(error_body('invalid api key')) is False)
expect('body rỗng → False', is_slip('') is False)
expect('body None → False', is_slip(None) is False)

# A rate-limit reply needs waiting, a syntax slip needs a retry without tools: the two detectors
# must never claim each other's body.
GROQ_RATE_LIMIT = (
    'on tokens per minute (TPM): Limit 12000, Used 8812, Requested 4701. Please try again in 7.5s.'
)
expect('lỗi hạn mức KHÔNG bị nhận nhầm thành lỗi cú pháp tool', is_slip(GROQ_RATE_LIMIT) is False)
expect(
    'lỗi cú pháp tool KHÔNG bị nhận nhầm thành lỗi hạn mức',
    limit_learner.parse_limit_error(400, GROQ_SLIP) is None,
)

# Part 3: the recovery path really exists inside the tool loop of engine.py.
engine_source = (ROOT / 'server' / 'engine.py').read_text(encoding='utf-8')
expect('vòng gọi tool có đếm số lần model vấp', 'syntax_slips += 1' in engine_source)
expect(
    'nấc 1: thử lại y nguyên (sinh chữ ngẫu nhiên, lần sau thường trúng)',
    'if syntax_slips < 2 and _is_tool_syntax_failure(body_text):' in engine_source,
)
expect('nấc 2: BỎ TOOL để cứu lấy câu trả lời', 'tools = []' in engine_source)
expect(
    'nấc 2: nói cho người dùng biết vì sao không dùng công cụ', 'naota_no_tools' in engine_source
)
expect('có trần, không thử lại vô hạn', 'syntax_slips < 2' in engine_source)

# Dropping tools mid-turn has two traps, and either one makes the next request fail with a 400.
PAYLOAD_TOOLS = "if tools:\n            payload['tools'] = tools"
expect(
    'bỏ tool thì KHÔNG gửi khoá tools rỗng (vài endpoint từ chối)', PAYLOAD_TOOLS in engine_source
)
# "state.pending = False" also appears elsewhere in engine.py, so the check reads only the
# recovery block; a loose search would stay green even after this line was removed here.
recovery_block = engine_source[engine_source.find('_is_tool_syntax_failure(body_text):') :][:900]
expect(
    'bỏ tool thì thôi ép gọi tool đã gỡ (kiểm trong ĐÚNG khối cứu hộ)',
    'state.pending = False' in recovery_block,
)
payload_block = engine_source[engine_source.find(PAYLOAD_TOOLS) :][:300]
expect('và chỗ dựng payload cũng chỉ ép khi còn tool', 'if state.pending:' in payload_block)

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_tool_syntax_recovery: tất cả pass')
