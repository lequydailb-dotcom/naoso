"""The MCP connection Test button must name the actual problem for common Google errors instead
of the blanket "Key chưa đúng hoặc chưa đủ quyền".

    python tests/run.py loi_ket_noi_google

Plain script, no pytest, no network.

Background: Google's hosted MCP servers (calendarmcp / gmailmcp.googleapis.com) are SEPARATE
APIs. They must be enabled on top of the regular API, and the account must join the Google
Workspace Developer Preview Program. Owners who followed the old guide only enabled Google
Calendar API, so OAuth succeeded and every tool call still came back 403. Naota then said the
key was wrong, which sent people chasing their key or even blaming the free OpenRouter brain.
These checks keep each message pointing at the thing that actually needs fixing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import re
import sys
from pathlib import Path

import mcp_hub

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


friendly = mcp_hub._friendly_tool_error
diagnose = mcp_hub.chan_doan_loi
hub_source = Path(mcp_hub.__file__).read_text(encoding='utf-8')

GOOGLE_DISABLED_ERROR = (
    'Google Calendar MCP API has not been used in project 123456789 before or it is disabled. '
    'Enable it by visiting https://console.developers.google.com/apis/api/calendarmcp.googleapis.com/'
    'overview?project=123456789 then retry. If you enabled this API recently, wait a few minutes '
    'for the action to propagate to our systems and retry.'
)
UNKNOWN_ERROR = 'something exploded: HTTP 500'

# --- 1. The MCP API is not enabled in the project (SERVICE_DISABLED), the usual case ------
mcp_disabled = friendly(GOOGLE_DISABLED_ERROR)
check("disabled API -> says it is 'chưa được bật' in the project", 'chưa được bật' in mcp_disabled)
check(
    "disabled API -> carries the enable link taken from Google's own error",
    'https://console.developers.google.com/apis/api/calendarmcp.googleapis.com' in mcp_disabled,
)
check(
    'disabled *mcp.googleapis.com server -> explains it is a SEPARATE API to enable',
    'riêng' in mcp_disabled.lower(),
)
check(
    'disabled *mcp.googleapis.com server -> mentions joining the Developer Preview',
    'developers.google.com/workspace/preview' in mcp_disabled,
)
check('disabled API -> no longer blames the key', 'Key chưa đúng' not in mcp_disabled)

# A regular API (not *mcp.googleapis.com) that is off: still "enable it", but no preview hint.
regular_disabled = friendly(
    GOOGLE_DISABLED_ERROR.replace('calendarmcp.googleapis.com', 'calendar-json.googleapis.com')
)
check("disabled regular API -> still says 'chưa được bật'", 'chưa được bật' in regular_disabled)
check(
    'disabled regular API -> no Developer Preview hint (it does not apply)',
    'workspace/preview' not in regular_disabled,
)

# --- 2. The token lacks a scope (a box was unticked on the consent screen) ----------------
missing_scope = friendly(
    '{"code": 403, "message": "Request had insufficient authentication scopes.", '
    '"status": "PERMISSION_DENIED"}'
)
check(
    'missing scope -> sign in again and tick every permission',
    'Đăng nhập lại' in missing_scope and 'tick' in missing_scope.lower(),
)

# --- 3. Broken or expired token -----------------------------------------------------------
no_credential = friendly(
    'Request is missing required authentication credential. Expected OAuth 2 access token, '
    'login cookie or other valid authentication credential.'
)
check('broken token -> sign in again', 'Đăng nhập lại' in no_credential)
revoked = friendly(
    '{"error": "invalid_grant", "error_description": "Token has been expired or revoked."}'
)
check('expired or revoked token -> sign in again', 'Đăng nhập lại' in revoked)

# --- 4. Unknown error -> old fallback wording, so the test cannot be green by default -----
unknown = friendly(UNKNOWN_ERROR)
check(
    'CANARY: an unknown error keeps the old sentence plus the raw text',
    unknown.startswith('Key chưa đúng hoặc chưa đủ quyền:') and 'HTTP 500' in unknown,
)
check("CANARY: an unknown error is not mislabelled 'chưa được bật'", 'chưa được bật' not in unknown)

# --- 4b. 403 PERMISSION_DENIED without the word scope: Developer Preview not joined -------
# Real case: create_event / list_calendars got "The caller does not have permission" and
# Naota decided its own hub was blocking the call, then asked to change the permission layer.
# The hub was not involved: the connection runs at full, allowed() lets it through, and a
# block from Naota is worded in Vietnamese with "bị chặn", never in English.
caller_denied = diagnose('The caller does not have permission')
check('403 caller-no-permission -> recognised, not empty', bool(caller_denied))
check(
    'says outright it is NOT Naota blocking (so nobody digs into the permission layer)',
    'KHÔNG phải Naota chặn' in caller_denied or 'không phải Naota chặn' in caller_denied.lower(),
)
check('points at the real fix: join the Developer Preview', 'workspace/preview' in caller_denied)
check(
    'reminds that joining is per account (switching accounts means joining again)',
    'TỪNG tài khoản' in caller_denied,
)
check(
    'mentions that a custom-domain account needs its administrator',
    'quản trị viên' in caller_denied,
)

# A missing scope also reports PERMISSION_DENIED; it must take the scope branch, not this one.
scope_with_denied = diagnose(
    '{"code":403,"message":"Request had insufficient authentication scopes.","status":"PERMISSION_DENIED"}'
)
check(
    'missing scope still takes the scope branch although the status is PERMISSION_DENIED',
    'workspace/preview' not in scope_with_denied and 'Đăng nhập lại' in scope_with_denied,
)

# CANARY: for an unknown error the diagnoser stays silent rather than guessing.
check(
    'CANARY: unknown error -> chan_doan_loi returns empty, no guess', diagnose(UNKNOWN_ERROR) == ''
)

# --- 4c. The diagnosis must reach REAL tool calls, not only the Test button ---------------
# Tool calls are where owners and models meet the error. _guard used to pass Google's English
# text through untouched, and the model drew the wrong conclusion from it.
guard_body = hub_source.split('def _guard(')[1].split('\n# =====')[0]
check('_guard attaches the diagnosis to tool results that errored', 'chan_doan_loi' in guard_body)
check(
    "_guard KEEPS Google's original text (adds to it, never replaces it)",
    '[Naota chẩn đoán]' in guard_body and '{outcome}' in guard_body,
)
check('it only attaches on real errors', "startswith('ERROR:')" in guard_body)

# --- 5. validate_connection really goes through the translator ----------------------------
validate_match = re.search(
    r'async def validate_connection.*?(?=\nasync def |\ndef |\Z)', hub_source, re.S
)
check(
    'validate_connection calls _friendly_tool_error (does not build the old string itself)',
    validate_match is not None and '_friendly_tool_error' in validate_match.group(0),
)

# --- 6. Messages shown in the UI carry Vietnamese diacritics (a hard project rule) --------
check('messages carry Vietnamese diacritics', 'ậ' in missing_scope or 'ậ' in no_credential)
LONG_DASHES = (chr(0x2014), chr(0x2013))
all_messages = (mcp_disabled, regular_disabled, missing_scope, no_credential, revoked, unknown)
has_long_dash = any(dash in text for text in all_messages for dash in LONG_DASHES)
check('không có em/en dash trong thông báo', not has_long_dash)

if failures:
    print(f'\nFAIL - test_loi_ket_noi_google: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_loi_ket_noi_google: tất cả pass')
