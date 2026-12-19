"""`naota_plan`: danh sách việc cho các bộ não API, hiện thành thẻ kế hoạch trong chat.

Claude Code (TodoWrite), Codex (update_plan) và Grok Build (todo_write) giữ một danh sách việc cho
việc dài và chat hiện nó thành thẻ "Kế hoạch 2/5" (turn_plan.py, chat-steps.js). Bảy bộ não API
(OpenRouter, OpenAI, Anthropic API, Gemini, Groq, DeepSeek, Ollama) không có tool như vậy nên thẻ
không bao giờ hiện với chúng. Đây chính là tool đó.

Nó không làm gì ngoài trả lời "đã lưu": danh sách tới dashboard qua sự kiện `tool_call` mà engine
vốn đã gửi (turn_plan đọc `naota_plan` như TodoWrite). Chi phí: tên, mô tả và schema là 545 ký tự,
khoảng 180-200 token mỗi request theo mức 3 ký tự một token Naota dùng để ước (đa số nhà cung cấp
có cache), cộng một vòng tool ngắn mỗi lần model cập nhật danh sách, mà model được dặn chỉ làm vậy
với việc từ ba bước trở lên. Chủ tắt được ở menu "+" của ô soạn (`settings.chat.plan_tool`).

Chỉ lượt chat của CHỦ có tool này (main._api_stream_mcp): bot khách hay việc nền không có khung
chat để vẽ."""

from __future__ import annotations

NAME = 'naota_plan'
MAX_ITEMS = 30
STATUSES = ('pending', 'in_progress', 'completed')

# Chữ cho MODEL đọc (không dịch theo ngôn ngữ giao diện, như mọi mô tả tool khác).
DESCRIPTION = (
    'Danh sách việc cho một việc từ 3 bước trở lên; người dùng thấy nó thành thẻ tiến độ trong '
    'khung chat. Gửi CẢ danh sách mỗi lần: một lần lúc bắt đầu, rồi mỗi khi một mục bắt đầu hay '
    'xong. Đúng một mục in_progress. Câu hỏi thường và việc một bước thì KHÔNG dùng.'
)

_ITEM_SCHEMA = {
    'type': 'object',
    'properties': {
        'content': {'type': 'string'},
        'status': {'type': 'string', 'enum': list(STATUSES)},
    },
    'required': ['content', 'status'],
}
SCHEMA = {
    'type': 'object',
    'properties': {'todos': {'type': 'array', 'items': _ITEM_SCHEMA}},
    'required': ['todos'],
}

_ROUTE = {
    'source_type': 'builtin',
    'source_id': 'naota-core',
    'effect': 'none',
    'required_mode': 'readonly',
    'health': 'healthy',
}


def enabled(cfg) -> bool:
    """Bật, trừ khi chủ đã tắt (`settings.chat.plan_tool = false`)."""
    chat = (cfg or {}).get('chat') or {}
    return chat.get('plan_tool', True) is not False


def _item_problem(position: int, item) -> str:
    """Lỗi của một mục, hoặc chuỗi rỗng khi mục hợp lệ."""
    if not isinstance(item, dict) or not str(item.get('content') or '').strip():
        return f'ERROR: mục {position} thiếu content.'
    status = str(item.get('status') or '')
    if status not in STATUSES:
        return (
            f"ERROR: mục {position} có status '{status}', chỉ nhận pending, in_progress, completed."
        )
    return ''


def check(args) -> str:
    """Câu trả lời của tool: một dòng "đã lưu", hoặc chỗ sai của danh sách để model gửi lại."""
    todos = args.get('todos') if isinstance(args, dict) else None
    if not isinstance(todos, list) or not todos:
        return 'ERROR: todos phải là một danh sách có ít nhất một mục {content, status}.'
    total = len(todos)
    if total > MAX_ITEMS:
        return f'ERROR: tối đa {MAX_ITEMS} mục; gộp các bước nhỏ lại.'
    for position, item in enumerate(todos, 1):
        problem = _item_problem(position, item)
        if problem:
            return problem
    states = [item['status'] for item in todos]
    if states.count('in_progress') > 1:
        return 'ERROR: chỉ một mục được in_progress cùng lúc.'
    completed = states.count('completed')
    if completed == total:
        return f'OK: xong cả {completed}/{total} mục.'
    return f'OK: đã lưu, xong {completed}/{total}. Làm tiếp; xong mục nào thì gửi lại cả danh sách.'


async def _call(args):
    return check(args)


def add_to(tools: list, route: dict) -> None:
    """Thêm tool vào (tools, route) của một engine API lấy từ mcp_hub.discover_all; đã có thì thôi."""
    if NAME in route:
        return
    tools.append(
        {'fn': NAME, 'server': 'naota', 'name': NAME, 'description': DESCRIPTION, 'schema': SCHEMA}
    )
    route[NAME] = {'call': _call, **_ROUTE}
