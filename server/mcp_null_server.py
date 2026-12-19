"""Một MCP server không có tool nào (stdio, mỗi dòng một tin JSON-RPC).

Lượt của bot khách trên Antigravity CLI (agy_acp.py) truyền server này dưới tên của mọi MCP server có
trong cấu hình HOME dùng chung của agy. Server truyền theo phiên là cái agy dùng khi HOME có server
cùng tên (đo với "naota" trên agy 1.5.15), nên các server riêng của chủ trả về danh sách tool rỗng
trong lượt đó. Bot chỉ đọc cũng nhận nó làm "naota" của mình: mức đó không có tool nào cả.

Chỉ dùng thư viện chuẩn, nên chạy được bằng `python -I` và không import gì của Naota."""

from __future__ import annotations

import json
import sys

PROTOCOL = '2025-06-18'

# Các lệnh liệt kê trả danh sách rỗng, kèm khoá chứa danh sách trong kết quả.
_EMPTY_LISTS = {
    'tools/list': 'tools',
    'resources/list': 'resources',
    'prompts/list': 'prompts',
    'resources/templates/list': 'resourceTemplates',
}
_NO_TOOL = {'isError': True, 'content': [{'type': 'text', 'text': 'No tools here.'}]}
_NOT_FOUND = {'code': -32601, 'message': 'Method not found'}


def _initialize(msg: dict) -> dict:
    params = msg.get('params')
    asked = params.get('protocolVersion') if isinstance(params, dict) else None
    return {
        'protocolVersion': str(asked or PROTOCOL),
        'capabilities': {'tools': {'listChanged': False}},
        'serverInfo': {'name': 'naota-none', 'version': '1'},
    }


def _result_for(method, msg: dict):
    """Phần `result` cho lệnh này, hoặc None khi không biết lệnh."""
    if method == 'initialize':
        return _initialize(msg)
    if method in _EMPTY_LISTS:
        return {_EMPTY_LISTS[method]: []}
    if method == 'ping':
        return {}
    if method == 'tools/call':
        return _NO_TOOL
    return None


def answer(msg: dict):
    """Câu trả lời cho một tin; None với thông báo (tin không có id)."""
    if not isinstance(msg, dict) or 'id' not in msg:
        return None
    reply = {'jsonrpc': '2.0', 'id': msg.get('id')}
    result = _result_for(msg.get('method'), msg)
    if result is None:
        reply['error'] = _NOT_FOUND
    else:
        reply['result'] = result
    return reply


def _respond(msg):
    """Thứ cần in ra cho một tin hay một lô tin; None khi không có gì để trả lời."""
    if isinstance(msg, list):
        replies = [reply for reply in map(answer, msg) if reply is not None]
        return replies or None
    return answer(msg)


def main() -> None:
    for raw in sys.stdin:
        text = raw.strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except ValueError:
            continue
        reply = _respond(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + '\n')
            sys.stdout.flush()


if __name__ == '__main__':
    main()
