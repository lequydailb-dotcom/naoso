"""The chat socket answers in the language of the page that opened it.

    python tests/run.py chat_socket_language

An HTTP middleware (`_ngon_ngu_thiet_bi`) picks each request's interface language from the
`naota_lang` cookie, but FastAPI never runs HTTP middleware for a WebSocket. Every line the
chat socket produced on its own (missing-file note, empty-promise note, "Stopped this
turn", errors) therefore followed the machine's ui_lang: Vietnamese on an English page.
"""

import _paths  # noqa: F401
import os
import tempfile
from pathlib import Path

state = tempfile.mkdtemp(prefix='naota-ws-lang-')
os.environ['NAOTA_STATE_DIR'] = state
os.environ['BRAINS_DIR'] = str(Path(state) / 'brains')
os.environ['NAOTA_SESSIONS_DB'] = str(Path(state) / 'sessions.db')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ENGLISH_PAGE = {'naota_lang': 'en'}
VIETNAMESE_PAGE = {'naota_lang': 'vi'}


def _socket_language(monkeypatch, cookies: dict, ui_lang: str) -> dict:
    """Open /ws with the given cookies on a machine set to `ui_lang`; report what it used."""
    observed = {}

    async def probe_socket(ws) -> None:
        observed['lang'] = main.localefmt.ngon_ngu_giao_dien()
        observed['note'] = main._missing_file_links_note(['notes/missing.md'])
        await ws.send_text('{}')

    monkeypatch.setattr(main, '_chat_socket', probe_socket)
    monkeypatch.setattr(main.cfgmod, 'gate_active', lambda: False)
    monkeypatch.setattr(main.localefmt, '_cau_hinh', lambda: {'ui_lang': ui_lang})
    client = TestClient(main.app)
    for name, value in cookies.items():
        client.cookies.set(name, value)
    # A loopback host gets past the WebSocket origin guard.
    with client.websocket_connect('ws://127.0.0.1/ws') as ws:
        ws.receive_text()
    return observed


def test_an_english_page_gets_english_on_a_vietnamese_machine(monkeypatch) -> None:
    observed = _socket_language(monkeypatch, ENGLISH_PAGE, 'vi')
    assert observed['lang'] == 'en'
    assert 'Files page' in observed['note'] and 'Tệp tin' not in observed['note']


def test_a_vietnamese_page_gets_vietnamese_on_an_english_machine(monkeypatch) -> None:
    observed = _socket_language(monkeypatch, VIETNAMESE_PAGE, 'en')
    assert observed['lang'] == 'vi' and 'Tệp tin' in observed['note']


def test_no_cookie_follows_the_machine(monkeypatch) -> None:
    assert _socket_language(monkeypatch, {}, 'en')['lang'] == 'en'
    assert _socket_language(monkeypatch, {}, 'vi')['lang'] == 'vi'


def test_the_language_does_not_leak_past_the_socket(monkeypatch) -> None:
    _socket_language(monkeypatch, ENGLISH_PAGE, 'vi')
    # Once the socket is closed, the per-request override must be cleared again.
    assert main.localefmt._UI_YEU_CAU.get() == ''
