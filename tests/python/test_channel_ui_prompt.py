"""The web channel block tells the model about naota_ui / naota_app_*, and chat titles
drop the UI context block.

    python tests/run.py channel_ui_prompt

Voice V1 adds its instructions only to the WEB channel block (the dashboard).
Telegram gets none of the dashboard-control lines: there is no dashboard to open
there, so they would only cost tokens and tempt the model into wrong calls. The
`[NGỮ CẢNH GIAO DIỆN: ...]` block that the dashboard puts in front of a question
has to be stripped from the chat title, the same way the FILE ĐANG MỞ block is
(forgetting this has caused the bug more than once).
"""

import _paths  # noqa: F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-chui-'))

import channel_context  # noqa: E402
import sessions  # noqa: E402

_failed_names = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failed_names.append(name)


web_block = channel_context.build_channel_block(
    'dashboard', {'session_id': 's123'}, False, 7777, '/brain'
)
telegram_block = channel_context.build_channel_block(
    'telegram', {'chat_id': 1, 'user_name': 'A'}, True, 7777, '/brain'
)

check('web: mentions naota_ui', 'naota_ui' in web_block)
check(
    'web: mentions naota_app_open / naota_app_close',
    'naota_app_open' in web_block and 'naota_app_close' in web_block,
)
check(
    'web: explains the NGỮ CẢNH GIAO DIỆN block',
    'NGỮ CẢNH GIAO DIỆN' in web_block and 'ngắt_lời' in web_block,
)
check('web: still carries the session id', 's123' in web_block)
check(
    'telegram: NO dashboard-control section',
    'naota_ui' not in telegram_block and 'NGỮ CẢNH GIAO DIỆN' not in telegram_block,
)

UI_CONTEXT_ONLY = (
    '[NGỮ CẢNH GIAO DIỆN: trang=kanban; chọn="đoạn abc"]\n\n' 'Tóm tắt giúp mình việc đang chạy'
)
PINNED_FILE_AND_UI_CONTEXT = (
    '[FILE ĐANG MỞ trong trình sửa của Naota: /b/a.md\nĐây là file]\n\n'
    '[NGỮ CẢNH GIAO DIỆN: trang=files; ngắt_lời="Doanh thu tháng này"]\n\n'
    'Viết tiếp phần kết luận'
)
check(
    'title: the UI context block is dropped',
    sessions.title_from_message(UI_CONTEXT_ONLY) == 'Tóm tắt giúp mình việc đang chạy',
)
check(
    'title: both the pinned file and the UI context are dropped',
    sessions.title_from_message(PINNED_FILE_AND_UI_CONTEXT) == 'Viết tiếp phần kết luận',
)
check(
    'title: a question that starts with [gấp] keeps it',
    sessions.title_from_message('[gấp] xem giúp anh doanh thu').startswith('[gấp]'),
)

if _failed_names:
    print('\nFAIL:', len(_failed_names), _failed_names)
    raise SystemExit(1)
print('\nOK - channel ui prompt')
