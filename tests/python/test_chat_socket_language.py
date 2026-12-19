"""Notes written by the chat socket follow the language of the page that opened the socket.

    python tests/run.py chat_socket_language

For plain HTTP, the middleware `_ngon_ngu_thiet_bi` reads the `naota_lang` cookie and sets the
interface language per request. FastAPI does not run HTTP middleware on a WebSocket, so the text
the chat socket made up itself (missing-file note, empty-promise note, "Stopped this turn",
errors) used the machine-wide ui_lang instead, and an English page got Vietnamese.
"""

import _paths  # noqa: F401
import os
import tempfile
from pathlib import Path

STATE_DIR = Path(tempfile.mkdtemp(prefix='naota-ws-lang-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE_DIR)
os.environ['BRAINS_DIR'] = str(STATE_DIR / 'brains')
os.environ['NAOTA_SESSIONS_DB'] = str(STATE_DIR / 'sessions.db')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ENGLISH_PAGE = {'naota_lang': 'en'}
VIETNAMESE_PAGE = {'naota_lang': 'vi'}
NO_COOKIE = {}
# Loopback is what lets the connection through the WebSocket origin check.
SOCKET_URL = 'ws://127.0.0.1/ws'


def language_inside_socket(monkeypatch, cookies, machine_lang):
    """Connect to /ws with `cookies` while the machine is set to `machine_lang`.

    The real socket handler is swapped for one that records the language in force and a sample
    note, then sends one frame so the client knows it may close.
    """
    captured = {}

    async def recording_handler(ws) -> None:
        captured['lang'] = main.localefmt.ngon_ngu_giao_dien()
        captured['note'] = main._missing_file_links_note(['notes/missing.md'])
        await ws.send_text('{}')

    monkeypatch.setattr(main, '_chat_socket', recording_handler)
    monkeypatch.setattr(main.cfgmod, 'gate_active', lambda: False)
    monkeypatch.setattr(main.localefmt, '_cau_hinh', lambda: {'ui_lang': machine_lang})
    browser = TestClient(main.app)
    for cookie_name, cookie_value in cookies.items():
        browser.cookies.set(cookie_name, cookie_value)
    with browser.websocket_connect(SOCKET_URL) as socket:
        socket.receive_text()
    return captured


def test_an_english_page_gets_english_on_a_vietnamese_machine(monkeypatch) -> None:
    captured = language_inside_socket(monkeypatch, ENGLISH_PAGE, 'vi')
    assert captured['lang'] == 'en'
    assert 'Files page' in captured['note'] and 'Tệp tin' not in captured['note']


def test_a_vietnamese_page_gets_vietnamese_on_an_english_machine(monkeypatch) -> None:
    captured = language_inside_socket(monkeypatch, VIETNAMESE_PAGE, 'en')
    assert captured['lang'] == 'vi' and 'Tệp tin' in captured['note']


def test_no_cookie_follows_the_machine(monkeypatch) -> None:
    assert language_inside_socket(monkeypatch, NO_COOKIE, 'en')['lang'] == 'en'
    assert language_inside_socket(monkeypatch, NO_COOKIE, 'vi')['lang'] == 'vi'


def test_the_language_does_not_leak_past_the_socket(monkeypatch) -> None:
    language_inside_socket(monkeypatch, ENGLISH_PAGE, 'vi')
    # With the socket closed, the per-request language must be back to "not set".
    assert main.localefmt._UI_YEU_CAU.get() == ''
