"""
Botcake bridge, reached through the catalog's "internal" transport. Botcake ships no MCP of its own, so Naota wraps
Botcake's Public API v1 as a set of tools that behave like an MCP server.
Checked against the live API: base https://botcake.io/api/public_api/v1, sent with the header
"access-token: <page token>" (Botcake > Cấu hình > Tích hợp > Public API).
spec["secrets"] = {"api_key": <token>, "page_id": <page id>}, supplied by mcp_store.resolved.
"""

import json

import httpx

BASE = 'https://botcake.io/api/public_api/v1'
_HEAD_SHARE = 0.6
_STRING = {'type': 'string'}


def _clip(text, max_chars=8000):
    """Keep the start and the end of a long reply, noting how many characters were dropped in between."""
    whole = str(text)
    if len(whole) <= max_chars:
        return whole
    start = int(max_chars * _HEAD_SHARE)
    end = max_chars - start
    dropped = len(whole) - start - end
    marker = f'\n… [KẾT QUẢ BỊ CẮT - bỏ {dropped:,} ký tự giữa] …\n'
    return whole[:start] + marker + whole[-end:]


def _t(name, description, props=None, required=None):
    schema = {'type': 'object', 'properties': props or {}, 'required': required or []}
    return {'name': name, 'description': description, 'inputSchema': schema}


def _by_psid(name, description):
    return _t(name, description, {'psid': _STRING}, ['psid'])


TOOLS = [
    _t(
        'botcake_customers',
        'Danh sách khách hàng (subscriber) của page Botcake, phân trang.',
        {'page': {'type': 'integer', 'description': 'trang, mặc định 1'}},
    ),
    _by_psid('botcake_customer', 'Lịch sử thao tác / chi tiết 1 khách theo PSID.'),
    _by_psid('botcake_customer_fields_get', 'Đọc custom field của 1 khách theo PSID.'),
    _t(
        'botcake_customer_fields_set',
        'Ghi 1 custom field cho khách (thao tác GHI).',
        {'psid': _STRING, 'field_name': _STRING, 'value': _STRING},
        ['psid', 'field_name', 'value'],
    ),
    _t('botcake_custom_fields', 'Danh sách custom field của page.'),
    _t('botcake_tags', 'Danh sách tag của page.'),
    _t('botcake_tag_statistic', 'Thống kê số khách theo tag.'),
    _t('botcake_flows', 'Danh sách flow (kịch bản chatbot) của page.'),
    _t(
        'botcake_flow_statistics',
        'Thống kê 1 flow theo flow_id.',
        {'flow_id': _STRING},
        ['flow_id'],
    ),
    _t(
        'botcake_send_flow',
        'GỬI 1 flow THẬT tới khách (PSID) - tin nhắn sẽ đến người thật, '
        'CHỈ dùng khi user yêu cầu rõ ràng. (Body API chưa verify 100% - nếu lỗi hãy báo lại.)',
        {'psid': _STRING, 'flow_id': _STRING},
        ['psid', 'flow_id'],
    ),
    _t('botcake_keywords', 'Danh sách keyword tự động trả lời của page.'),
    _t('botcake_sequences', 'Danh sách sequence (chuỗi tin nhắn định kỳ) của page.'),
    _t('botcake_message_templates', 'Danh sách message template của page.'),
]

_PAGE = '/pages/{page_id}'
_CUSTOMER = _PAGE + '/customer/{psid}'
# tool name -> (HTTP method, path with {page_id}, {psid} and {flow_id} filled in at call time)
_ROUTES = {
    'botcake_customers': ('GET', _PAGE + '/customer'),
    'botcake_customer': ('GET', _CUSTOMER),
    'botcake_customer_fields_get': ('GET', _CUSTOMER + '/customer_fields'),
    'botcake_customer_fields_set': ('POST', _CUSTOMER + '/customer_fields'),
    'botcake_custom_fields': ('GET', _PAGE + '/custom_fields'),
    'botcake_tags': ('GET', _PAGE + '/get_list_tag'),
    'botcake_tag_statistic': ('GET', _PAGE + '/get_tag_statistic'),
    'botcake_flows': ('GET', _PAGE + '/flows'),
    'botcake_flow_statistics': ('GET', _PAGE + '/flows/{flow_id}/statistics'),
    'botcake_send_flow': ('POST', _PAGE + '/flows/send_flow'),
    'botcake_keywords': ('GET', _PAGE + '/keywords'),
    'botcake_sequences': ('GET', _PAGE + '/sequences/'),
    'botcake_message_templates': ('GET', _PAGE + '/message_templates'),
}
# tools that send a JSON body, and which argument names go into it
_BODY_FIELDS = {
    'botcake_customer_fields_set': ('field_name', 'value'),
    'botcake_send_flow': ('psid', 'flow_id'),
}


async def list_tools(spec):
    return TOOLS


def _request_parts(tool, args):
    """Query parameters and JSON body for one tool call."""
    query = {'page': int(args.get('page') or 1)} if tool == 'botcake_customers' else {}
    names = _BODY_FIELDS.get(tool)
    payload = {name: args.get(name) for name in names} if names else None
    return query, payload


def _readable(response):
    try:
        return _clip(json.dumps(response.json(), ensure_ascii=False))
    except ValueError:
        return _clip(response.text or '(rỗng)')


async def call(tool, arguments, spec):
    secrets = (spec or {}).get('secrets') or {}
    token = secrets.get('api_key', '')
    page_id = str(secrets.get('page_id', '')).strip()
    if not token or not page_id:
        return 'ERROR: kết nối Botcake thiếu page_id/API key - sửa lại ở trang Kết nối'
    route = _ROUTES.get(tool)
    if route is None:
        return f"ERROR: tool '{tool}' không tồn tại trong cầu nối Botcake"
    method, template = route
    args = arguments or {}
    url = BASE + template.format(
        page_id=page_id,
        psid=str(args.get('psid', '')).strip(),
        flow_id=str(args.get('flow_id', '')).strip(),
    )
    query, payload = _request_parts(tool, args)
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            response = await http.request(
                method, url, params=query or None, json=payload, headers={'access-token': token}
            )
        if response.status_code >= 400:
            return f"ERROR: Botcake {response.status_code}: {(response.text or '')[:300]}"
        return _readable(response)
    except Exception as exc:
        return f'ERROR: Botcake không phản hồi: {type(exc).__name__}: {exc}'
