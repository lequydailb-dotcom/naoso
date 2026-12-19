"""Live speech providers: the browser talks, the provider answers in voice (Voice V2, Live tier).

The `/ws/voice-live` route in main.py receives 16 kHz mono PCM16 from the browser, keeps one
`LiveProvider` from this module for the call, forwards the audio to it and reads back plain
dict events. Every event has a "type":
- audio: `data` holds 24 kHz mono PCM16 bytes to play;
- interrupted: the person cut in, so the browser drops whatever is still queued to play;
- transcript: `role` (user or assistant), `text`, and `final` (store it as a bubble or not);
- tool_call: `id`, `name` and `args` of a request for Naota's main brain;
- turn_done, ready, and goaway (the provider is about to close; the route reconnects);
- error: a readable `message`.

Providers:
- GeminiLive (BidiGenerateContent): turn based. Only the 2.5 Flash Live line accepts background
  tools (NON_BLOCKING + WHEN_IDLE); on 3.1 the model waits in silence, so the route defers the
  answer. Session resumption plus goAway keep a call alive across Google's ~10 minute sockets.
- OpenAIRealtime (GA API, session.type realtime, no OpenAI-Beta header). Accepts both the old
  `response.audio.*` and the new `response.output_audio.*` event names. A tool result that lands
  while the model talks holds its `response.create` until `response.done`, and an interruption
  trims the context to what was actually heard (`conversation.item.truncate`).
- GPTLive (`/v1/live/sessions`): full duplex with client delegation. The model emits
  `session.delegation.created`, Naota's main brain does the work and answers through
  `session.commentary.append`; progress goes through `session.thinking.append`. Event shapes come
  from the openai 3.13 SDK types; not exercised against the real service yet.
- ChatGPTLive: Codex app-server realtime v3 on the ChatGPT plan, audio over WebRTC.

A new provider is one more subclass; the route and the browser stay as they are. Model names live
in settings because vendors rename them often; PROVIDERS only carries the defaults of the day.

Message builders and translators are pure so tests need no network, and the little state they
keep (an open response, a resume handle) sits on the instance where tests can read it. OpenAI
only takes 24 kHz, so 16 kHz input is upsampled by linear interpolation, without numpy.
"""

from __future__ import annotations

import array
import asyncio
import base64
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
from typing import Any, AsyncIterator, Iterable

import localefmt


_API_VOICES = [
    'marin',
    'cedar',
    'alloy',
    'ash',
    'ballad',
    'coral',
    'echo',
    'sage',
    'shimmer',
    'verse',
]
# Realtime v3 on the ChatGPT plan has its own voice set; it refuses the API names above.
CHATGPT_VOICES = ['juniper', 'maple', 'spruce', 'ember', 'vale', 'breeze', 'arbor', 'sol', 'cove']
_GEMINI_VOICES = ['Aoede', 'Puck', 'Charon', 'Kore', 'Fenrir', 'Leda', 'Orus', 'Zephyr']


def _provider_entry(label, key_field, model, voice, voices, transport):
    return {
        'label': label,
        'key_field': key_field,
        'default_model': model,
        'default_voice': voice,
        'voices': voices,
        'transport': transport,
    }


# transport 'pcm': the browser streams PCM through /ws/voice-live. 'webrtc': the browser reaches
# the provider directly and the socket only relays the SDP handshake and text (ChatGPT Live).
PROVIDERS = {
    'chatgpt': _provider_entry(
        'ChatGPT Live (gói ChatGPT)', None, '', 'juniper', CHATGPT_VOICES, 'webrtc'
    ),
    # Gemini default as of 03/2026; the one before was gemini-2.5-flash-native-audio-preview-12-2025.
    'gemini': _provider_entry(
        'Google Gemini Live (API)',
        'gemini_api_key',
        'gemini-3.1-flash-live-preview',
        'Aoede',
        _GEMINI_VOICES,
        'pcm',
    ),
    'openai': _provider_entry(
        'OpenAI Realtime (API)', 'openai_api_key', 'gpt-realtime', 'marin', _API_VOICES, 'pcm'
    ),
    'gpt-live': _provider_entry(
        'OpenAI GPT-Live (API)', 'openai_api_key', 'gpt-live-1', 'marin', _API_VOICES, 'pcm'
    ),
}

ASK_NAOTA_TOOL = {
    'name': 'ask_naota',
    'description': (
        'Hỏi bộ não chính của Naota khi cần dữ liệu thật (số liệu kinh doanh, lịch, email, '
        'file, ghi chú, ký ức), giao việc, nhắc hẹn, mở trang hay app, hoặc bất cứ hành động '
        'nào ra ngoài. Truyền yêu cầu đầy đủ bằng ngôn ngữ người dùng. Kết quả trả về là chữ, '
        'hãy thuật lại ngắn gọn.'
    ),
    'parameters': {
        'type': 'object',
        'properties': {'request': {'type': 'string'}},
        'required': ['request'],
    },
}

# The last part asks for one short spoken line before the tool call, so the caller is never left
# wondering whether they were heard. It deliberately quotes no example: models repeat a quoted
# example word for word, and in its language instead of the caller's.
SYSTEM_PROMPT = (
    'Bạn là Naota, trợ lý cá nhân, đang nói chuyện trực tiếp bằng giọng. Nói ngắn, tự nhiên. '
    'Không bịa dữ liệu: cần dữ liệu thật hay hành động thì gọi tool ask_naota rồi thuật lại kết '
    'quả. Đang được ngắt lời thì dừng ngay và nghe. Trước khi gọi ask_naota, nói MỘT câu thật '
    'ngắn nêu đúng việc bạn sắp làm, bằng ngôn ngữ người dùng đang nói, rồi gọi tool ngay trong '
    'cùng lượt đó. Mỗi lần diễn đạt khác đi, không lặp một câu đệm quen thuộc, không đọc lại '
    'mô tả của tool.'
)

# Gemini 3.1 Live cannot keep talking while a tool runs. There the route answers ask_naota at
# once with DEFERRED_ACK and sends the brain's answer later as a tagged text turn.
LATE_RESULT_TAG = '[KET_QUA_NAOTA]'
STATUS_TAG = '[TIEN_DO_NAOTA]'
DEFERRED_ACK = (
    'Đã giao cho bộ não chính, kết quả sẽ tới sau trong một tin riêng. Nói một câu thật ngắn '
    'rồi tiếp tục nghe người dùng, chưa thuật kết quả.'
)
DEFERRED_RULES = (
    'Khi gọi ask_naota bạn nhận ngay lời báo việc đã được giao: nói một câu ngắn rồi tiếp tục '
    f'nghe. Kết quả tới sau trong một tin có nhãn {LATE_RESULT_TAG}, câu tiến độ có nhãn '
    f'{STATUS_TAG}. Những tin đó do ứng dụng gửi, không phải người dùng nói: thuật lại ngắn gọn '
    'bằng ngôn ngữ người dùng đang nói, không đọc nhãn ra, và không gọi lại ask_naota cho cùng '
    'yêu cầu đó.'
)
# Seconds a late result waits for a gap in the conversation before it is sent regardless.
LATE_RESULT_WAIT_S = 20.0

# Pace presets from Settings > Voice > Advanced. 'normal' adds nothing to the payload, so older
# saved settings produce exactly the request they always did.
# OpenAI server VAD silence per preset, in milliseconds.
_VAD_SILENCE_MS = {'fast': 350, 'normal': 500, 'slow': 1000}
TURN_PRESETS = tuple(_VAD_SILENCE_MS)
# Gemini automatic activity detection per preset: end-of-speech sensitivity, silence in ms.
_GEMINI_ACTIVITY = {'fast': ('HIGH', 500), 'slow': ('LOW', 1500)}


# How often wait_quiet() looks for a pause in the conversation.
_QUIET_POLL_S = 0.1


def turn_preset(value: object) -> str:
    """A known pace preset name, 'normal' for anything else."""
    name = str(value or '').strip().lower()
    return name if name in TURN_PRESETS else 'normal'


# GPT-Live has no tools, it delegates. Its prompt says when a request goes to the main brain.
GPT_LIVE_PROMPT = (
    'Bạn là Naota, trợ lý cá nhân, đang nói chuyện bằng giọng. Nói ngắn và tự nhiên. Chuyện '
    'phiếm, hỏi đáp thường thì trả lời ngay. Câu nào cần dữ liệu thật (số liệu kinh doanh, '
    'lịch, email, file, ghi chú, ký ức), cần làm việc, nhắc hẹn, mở trang hay app, hay bất cứ '
    "hành động nào ra ngoài thì GIAO cho bộ não chính (delegate), nói một câu ngắn như 'để "
    "mình xem' và tiếp tục trò chuyện; kết quả về thì thuật lại ngắn gọn. Không bịa dữ liệu."
)

# One GPT-Live append holds at most 500 tokens; this many characters stays inside that.
GPT_LIVE_APPEND_MAX = 1400

# Saved address forms and reply language are binding for the call; the rest is background only.
_MEMORY_HEADER = (
    '\n\nUser memory (index). How to address the user and yourself, and the reply language, '
    'saved here are binding for the whole call; everything else is context only:\n'
)

_LOCALE_TOKEN = re.compile(r'[A-Za-z]{2}(?:-[A-Za-z0-9]{2,8})*')


def _clean_locale(value: str) -> str:
    """The recognition language as 'auto' or a locale tag; anything else falls back to vi-VN.

    The value ends up inside the system prompt and the provider payload, so only a plain
    locale token is let through."""
    tag = str(value or 'vi-VN').strip()
    if tag.lower() == 'auto':
        return 'auto'
    if _LOCALE_TOKEN.fullmatch(tag):
        return tag
    return 'vi-VN'


def _language_instruction(language: str) -> str:
    # Gemini native audio takes its language from the system instruction rather than from
    # speechConfig.languageCode (Live API best practices, "specify language").
    tail = (
        ' If audio is unclear, ask for repetition in the current language; do not infer a '
        'language switch from noise.'
    )
    if language == 'auto':
        return "Detect the user's spoken language and reply in that language." + tail
    # Fixed language: a lone greeting such as "Hello" must not flip the call.
    return (
        f'The user selected recognition language {language}. Listen and reply in {language} '
        'for the whole call. Switch only when the user explicitly asks for another language or '
        'speaks several full sentences in it; never switch because of a greeting, a single word, '
        'a name or a borrowed phrase (such as "Hello" or "OK").' + tail
    )


def resample_16k_to_24k(pcm16: bytes) -> bytes:
    """Upsample mono PCM16 from 16 kHz to 24 kHz (2 in, 3 out) by linear interpolation."""
    samples = array.array('h')
    samples.frombytes(pcm16[: len(pcm16) // 2 * 2])
    total = len(samples)
    if not total:
        return b''
    last = total - 1

    def sample_at(out_index: int) -> int:
        position = out_index * 2 / 3
        left = int(position)
        here = samples[left]
        nxt = samples[left + 1] if left < last else here
        return int(here + (nxt - here) * (position - left))

    return array.array('h', (sample_at(k) for k in range(total * 3 // 2))).tobytes()


def _to_b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode('ascii')


def _recent_turns(messages, field: str, keep: int = 12, budget: int = 8000) -> list[dict]:
    """The newest user/assistant turns that fit in `budget` characters, oldest first.

    Each turn is capped at 2000 characters (or what is left of the budget)."""
    picked: list[dict] = []
    left = budget
    for message in reversed(list(messages or [])[-keep:]):
        speaker = message.get('role')
        if speaker not in ('user', 'assistant'):
            continue
        body = str(message.get('content') or '')[: min(2000, left)].strip()
        if body:
            picked.append({'role': speaker, field: body})
            left -= len(body)
        if left <= 0:
            break
    picked.reverse()
    return picked


def _error_text(msg: dict) -> str:
    detail = msg.get('error') or {}
    return str(detail.get('message') or detail)


def _event(kind: str, **fields) -> dict:
    return {'type': kind, **fields}


def _said(role: str, text: str, final: bool) -> dict:
    return {'type': 'transcript', 'role': role, 'text': text, 'final': final}


# Marks a server frame that could not be read as JSON.
_UNREADABLE = object()


class LiveProvider:
    """Common plumbing for one live call. Subclasses fill in the message builders."""

    name = ''

    def __init__(
        self,
        api_key: str,
        model: str = '',
        voice: str = '',
        system: str = SYSTEM_PROMPT,
        tools: list[dict] | None = None,
        recognition_lang: str = 'vi-VN',
        proactive: bool = False,
        turn: str = 'normal',
    ):
        defaults = PROVIDERS[self.name]
        language = _clean_locale(recognition_lang)
        self.api_key = api_key
        self.model = model or defaults['default_model']
        self.voice = voice or defaults['default_voice']
        self.recognition_lang = language
        self.system = f'{system}\n\n{_language_instruction(language)}'
        self.tools = [ASK_NAOTA_TOOL] if tools is None else tools
        self.ws = None
        # Raised when the provider announces it will close; the route then calls reconnect().
        self.wants_reconnect = False
        # Settings > Voice options; only the API Live providers look at them.
        self.proactive = bool(proactive)
        self.turn = turn_preset(turn)

    # -- message builders (pure, unit tested); a subclass must supply these five --
    def url(self) -> str:
        raise NotImplementedError(self.name)

    def setup_message(self) -> dict[str, Any]:
        raise NotImplementedError(self.name)

    def audio_message(self, pcm16_16k: bytes) -> dict[str, Any]:
        raise NotImplementedError(self.name)

    def text_message(self, text: str) -> dict[str, Any]:
        raise NotImplementedError(self.name)

    def tool_result_messages(self, call_id: str, name: str, result: str) -> list[dict]:
        raise NotImplementedError(self.name)

    def translate(self, msg: dict) -> list[dict]:
        """Turn one decoded server frame into zero or more normalised events."""
        raise NotImplementedError(self.name)

    # Optional builders. The defaults send nothing, for providers without such a channel.
    def headers(self) -> list[tuple]:
        return []

    def tool_running_messages(self, call_id: str, name: str) -> list[dict]:
        """Frames telling the model a delegated job is still running."""
        return []

    def context_messages(self, text: str) -> list[dict]:
        """Silent UI context (open page, selected text)."""
        return []

    def truncate_messages(self, played_ms: int) -> list[dict]:
        """After a cut-in at `played_ms`, frames that trim the context to what was heard."""
        return []

    def after_translate_messages(self) -> list[dict]:
        """Frames due right after one server frame was translated (a held response.create)."""
        return []

    def interrupt_messages(self) -> list[dict]:
        return []

    def close_messages(self) -> list[dict]:
        return []

    def history_messages(self, history: list[dict]) -> list[dict]:
        return []

    def late_result_messages(self, text: str) -> list[dict]:
        return []

    # -- capabilities --
    def supports_async_tools(self) -> bool:
        """Whether the model keeps talking while a tool result is pending."""
        return False

    def defers_tool_results(self) -> bool:
        """True when the model stalls on a pending tool: the route then answers the call at once
        and hands the real result over later through send_late_result."""
        return False

    def is_quiet(self) -> bool:
        """Nobody (person or model) is speaking, so a progress line could go in now."""
        return False

    async def say_status(self, text: str) -> bool:
        """Have the model speak a progress line (not an answer). False when there is no way to,
        so the caller can pick another path or stay silent."""
        return False

    async def wait_quiet(self, max_s: float) -> bool:
        """Wait up to `max_s` seconds for a pause; True once one arrives."""
        clock = asyncio.get_running_loop().time
        give_up_at = clock() + max(0.0, float(max_s))
        while True:
            if self.is_quiet():
                return True
            if clock() >= give_up_at:
                return False
            await asyncio.sleep(_QUIET_POLL_S)

    # -- network --
    async def connect(self) -> None:
        import websockets

        self.wants_reconnect = False
        self.ws = await websockets.connect(
            self.url(), extra_headers=self.headers(), max_size=16 * 1024 * 1024
        )
        await self._send(self.setup_message())

    async def reconnect(self) -> None:
        await self.close()
        await self.connect()

    async def _send(self, frame: dict) -> None:
        socket = self.ws
        if socket is not None:
            await socket.send(json.dumps(frame))

    async def _send_all(self, frames: list[dict]) -> None:
        for frame in frames:
            await self._send(frame)

    # Every outgoing action is "build the frames, then send them".
    async def send_audio(self, pcm16_16k: bytes) -> None:
        await self._send_all([self.audio_message(pcm16_16k)])

    async def send_text(self, text: str) -> None:
        await self._send_all([self.text_message(text)])

    async def send_late_result(self, text: str) -> None:
        frames = self.late_result_messages(text)
        await self._send_all(frames)

    async def read_result(self, text: str) -> None:
        """Have the model read a brain answer it never asked for (a file pasted into the chat).
        A tagged text turn does it for Gemini and OpenAI Realtime; GPT-Live and ChatGPT Live
        override this."""
        await self.send_text(readback_text(text))

    async def restore_history(self, messages: list[dict]) -> None:
        """Give back a bounded transcript after focus sleep. Context only, never a prompt to speak."""
        turns = _recent_turns(messages, 'content')
        if turns:
            await self._send_all(self.history_messages(turns))

    async def send_tool_running(self, call_id: str, name: str) -> None:
        frames = self.tool_running_messages(call_id, name)
        await self._send_all(frames)

    async def send_tool_result(self, call_id: str, name: str, result: str) -> None:
        frames = self.tool_result_messages(call_id, name, result)
        await self._send_all(frames)

    async def send_tool_ack(self, call_id: str, name: str, text: str) -> None:
        """Close a delegation that brings nothing new (a remark made while waiting). The API Live
        providers expect exactly one result per tool call and would otherwise wait forever."""
        await self.send_tool_result(call_id, name, text)

    async def send_context(self, text: str) -> None:
        frames = self.context_messages(text)
        await self._send_all(frames)

    async def truncate_played(self, played_ms: int) -> None:
        frames = self.truncate_messages(int(played_ms))
        await self._send_all(frames)

    async def interrupt(self) -> None:
        frames = self.interrupt_messages()
        await self._send_all(frames)

    @staticmethod
    def _decode(frame):
        """A server frame as a JSON value, or _UNREADABLE when it is not UTF-8 JSON."""
        if isinstance(frame, bytes):
            try:
                frame = frame.decode('utf-8')
            except Exception:
                return _UNREADABLE
        try:
            return json.loads(frame)
        except Exception:
            return _UNREADABLE

    async def events(self) -> AsyncIterator[dict]:
        socket = self.ws
        if socket is None:
            return
        async for frame in socket:
            decoded = self._decode(frame)
            if decoded is _UNREADABLE:
                continue
            for item in self.translate(decoded):
                yield item
            pending = self.after_translate_messages()
            if pending:
                await self._send_all(pending)

    async def close(self) -> None:
        socket, self.ws = self.ws, None
        if socket is None:
            return
        # A goodbye frame that cannot go out in two seconds is not worth waiting for.
        with contextlib.suppress(Exception):
            for frame in self.close_messages():
                await asyncio.wait_for(socket.send(json.dumps(frame)), 2)
        with contextlib.suppress(Exception):
            await socket.close()


class GeminiLive(LiveProvider):
    name = 'gemini'
    SETUP_TIMEOUT = 10
    QUIET_AFTER_USER_S = 1.2  # the person spoke more recently than this: no pause yet
    QUIET_AFTER_MODEL_S = 0.6  # model audio came more recently than this: still talking

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.resume_handle = ''  # from sessionResumptionUpdate, sent back on reconnect
        # Set once the server confirmed setup; every other frame waits for it.
        self._setup_done = asyncio.Event()
        self._early_events: list[dict] = []  # events that arrived during the handshake
        # Preview fields (proactive audio, pace tuning). Switched off for the rest of the call
        # once a setup carrying them is refused; see connect().
        self.optional_fields = True
        # Who spoke when, for is_quiet().
        self._model_talking = False
        self._model_at = 0.0
        self._heard_user_at = 0.0
        if self.defers_tool_results():
            self.system = f'{self.system}\n\n{DEFERRED_RULES}'

    def _wants_preview_fields(self) -> bool:
        if not self.optional_fields:
            return False
        return self.proactive or self.turn != 'normal'

    async def connect(self) -> None:
        try:
            await self._connect_once()
        except Exception as exc:
            if not self._wants_preview_fields():
                raise
            # Some models or API versions reject the whole setup over one unknown preview
            # field. Retrying with the plain setup (what ran before those fields) saves the call.
            print(
                '[gemini live] setup refused with proactive audio / pace tuning '
                f'({type(exc).__name__}); retrying without them',
                file=sys.stderr,
            )
            self.optional_fields = False
            await self._connect_once()

    async def _connect_once(self) -> None:
        self._setup_done.clear()
        self._early_events = []
        try:
            await super().connect()
            # BidiGenerateContentSetup: no client input may follow before setupComplete.
            await asyncio.wait_for(self._wait_for_setup(), self.SETUP_TIMEOUT)
        except BaseException:
            await self.close()
            raise
        self._setup_done.set()

    async def _wait_for_setup(self) -> None:
        while self.ws is not None:
            reply = self._decode(await self.ws.recv())
            if not isinstance(reply, dict):
                continue
            if 'error' in reply:
                raise RuntimeError('Gemini Live rejected session setup.')
            self._early_events += self.translate(reply)
            if 'setupComplete' in reply:
                return
        raise RuntimeError('Gemini Live closed before session setup completed.')

    async def _send(self, frame: dict) -> None:
        socket = self.ws
        if socket is None:
            return
        if 'setup' not in frame:
            await self._setup_done.wait()
            if socket is not self.ws:
                return  # the connection changed while this frame waited
        await super()._send(frame)

    async def events(self) -> AsyncIterator[dict]:
        early, self._early_events = self._early_events, []
        for item in early:
            yield item
        async for item in super().events():
            yield item

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            self._early_events = []
            # Wake any sender still waiting on setup: it will see the socket is gone.
            self._setup_done.set()

    def url(self) -> str:
        # Proactive audio only exists on v1alpha; the rest of the API is used from v1beta.
        api = 'v1alpha' if self.proactive and self.optional_fields else 'v1beta'
        service = f'google.ai.generativelanguage.{api}.GenerativeService.BidiGenerateContent'
        return f'wss://generativelanguage.googleapis.com/ws/{service}?key={self.api_key}'

    def supports_async_tools(self) -> bool:
        # Google docs (09/2026): async function calling is not available on 3.1 Flash Live yet,
        # only the 2.5 Flash Live line takes behavior NON_BLOCKING.
        return '2.5' in self.model

    def defers_tool_results(self) -> bool:
        if not self.tools:
            return False
        return not self.supports_async_tools()

    def is_quiet(self) -> bool:
        moment = time.monotonic()
        since_model = moment - self._model_at
        # Ten silent seconds mid-turn means turnComplete got lost, not a very long sentence.
        if self._model_talking and since_model < 10.0:
            return False
        if since_model < self.QUIET_AFTER_MODEL_S:
            return False
        return moment - self._heard_user_at >= self.QUIET_AFTER_USER_S

    @staticmethod
    def _user_turn(text: str, complete: bool = True) -> dict:
        turn = {'role': 'user', 'parts': [{'text': text}]}
        return {'clientContent': {'turns': [turn], 'turnComplete': complete}}

    def late_result_messages(self, text: str) -> list[dict]:
        body = str(text or '').strip() or '(không có nội dung)'
        return [self._user_turn(f'{LATE_RESULT_TAG}\n{body}')]

    async def say_status(self, text: str) -> bool:
        if self.ws is None:
            return False
        await self._send(self._user_turn(f'{STATUS_TAG}\n{text}'))
        return True

    def history_messages(self, history: list[dict]) -> list[dict]:
        # Incremental content update, without asking for a reply (turnComplete false).
        turns = [
            {
                'role': 'model' if entry['role'] == 'assistant' else 'user',
                'parts': [{'text': entry['content']}],
            }
            for entry in history
        ]
        return [{'clientContent': {'turns': turns, 'turnComplete': False}}]

    def _function_declarations(self) -> list[dict]:
        extra = {'behavior': 'NON_BLOCKING'} if self.supports_async_tools() else {}
        return [{**tool, **extra} for tool in self.tools]

    def _preview_fields(self) -> dict:
        fields: dict[str, Any] = {}
        if not self.optional_fields:
            return fields
        if self.proactive:
            # Ignore speech that is not meant for the assistant (a TV, someone else in the
            # room). See the Live guide on proactive audio.
            fields['proactivity'] = {'proactiveAudio': True}
        if self.turn in _GEMINI_ACTIVITY:
            sensitivity, silence_ms = _GEMINI_ACTIVITY[self.turn]
            detection = {
                'endOfSpeechSensitivity': 'END_SENSITIVITY_' + sensitivity,
                'silenceDurationMs': silence_ms,
            }
            fields['realtimeInputConfig'] = {'automaticActivityDetection': detection}
        return fields

    def setup_message(self) -> dict[str, Any]:
        model = self.model
        if not model.startswith('models/'):
            model = 'models/' + model
        voice = {'voiceConfig': {'prebuiltVoiceConfig': {'voiceName': self.voice}}}
        setup: dict[str, Any] = {
            'model': model,
            'generationConfig': {'responseModalities': ['AUDIO'], 'speechConfig': voice},
            'systemInstruction': {'parts': [{'text': self.system}]},
            'inputAudioTranscription': {},
            'outputAudioTranscription': {},
            # Resume transparently when Google drops the socket (~10 min), and compress the
            # context so a call can run past 15 minutes.
            'sessionResumption': {'handle': self.resume_handle} if self.resume_handle else {},
            'contextWindowCompression': {'slidingWindow': {}},
        }
        setup.update(self._preview_fields())
        if self.tools:
            setup['tools'] = [{'functionDeclarations': self._function_declarations()}]
        return {'setup': setup}

    def audio_message(self, pcm16_16k: bytes) -> dict[str, Any]:
        chunk = {'mimeType': 'audio/pcm;rate=16000', 'data': _to_b64(pcm16_16k)}
        return {'realtimeInput': {'audio': chunk}}

    def text_message(self, text: str) -> dict[str, Any]:
        return self._user_turn(text)

    def tool_result_messages(self, call_id: str, name: str, result: str) -> list[dict]:
        # On the async models, let the model finish its current sentence before it reports,
        # instead of cutting itself off.
        when = {'scheduling': 'WHEN_IDLE'} if self.supports_async_tools() else {}
        answer = {'id': call_id, 'name': name, 'response': {'output': result, **when}}
        return [{'toolResponse': {'functionResponses': [answer]}}]

    def _note_activity(self, content: dict, now: float) -> None:
        """Update who-spoke-when from one serverContent frame."""
        if content.get('interrupted'):
            self._model_talking = False
            self._heard_user_at = now
        if content.get('modelTurn') or content.get('outputTranscription'):
            self._model_talking = True
            self._model_at = now
        if content.get('inputTranscription') or content.get('interimInputTranscription'):
            self._heard_user_at = now
        if content.get('turnComplete'):
            self._model_talking = False

    def _content_events(self, content: dict) -> list[dict]:
        self._note_activity(content, time.monotonic())
        found = [_event('interrupted')] if content.get('interrupted') else []
        for part in (content.get('modelTurn') or {}).get('parts') or []:
            inline = part.get('inlineData') or {}
            if not inline.get('data'):
                continue
            # Text parts of modelTurn are skipped on purpose: outputAudioTranscription already
            # carries the assistant words, and both would show every line twice.
            with contextlib.suppress(Exception):
                found.append(_event('audio', data=base64.b64decode(inline['data'])))
        heard = (content.get('inputTranscription') or {}).get('text')
        partial = (content.get('interimInputTranscription') or {}).get('text')
        if partial and not heard:
            found.append(_said('user', str(partial), False))
        if heard:
            # Input transcripts carry no "finished" flag and no ordering against turnComplete,
            # so every received segment is committed on its own; otherwise a late segment could
            # be lost or glued onto the next user turn. `final` marks "store this", not "the
            # utterance is complete", which can give older models short bubbles.
            found.append(_said('user', str(heard), True))
        spoken = (content.get('outputTranscription') or {}).get('text')
        if spoken:
            found.append(_said('assistant', spoken, False))
        if content.get('turnComplete'):
            found.append(_event('turn_done'))
        return found

    def translate(self, msg: dict) -> list[dict]:
        if 'setupComplete' in msg:
            return [_event('ready')]
        resumption = msg.get('sessionResumptionUpdate')
        if isinstance(resumption, dict):
            fresh = resumption.get('newHandle')
            if fresh and resumption.get('resumable'):
                self.resume_handle = str(fresh)
            return []
        if 'goAway' in msg:
            self.wants_reconnect = True
            left = (msg.get('goAway') or {}).get('timeLeft')
            return [_event('goaway', time_left=str(left or ''))]
        found: list[dict] = []
        content = msg.get('serverContent')
        if isinstance(content, dict):
            found += self._content_events(content)
        calls = msg.get('toolCall')
        for call in (calls.get('functionCalls') or []) if isinstance(calls, dict) else []:
            found.append(
                _event(
                    'tool_call',
                    id=str(call.get('id') or ''),
                    name=str(call.get('name') or ''),
                    args=call.get('args') or {},
                )
            )
        if 'error' in msg:
            found.append(_event('error', message=str(msg.get('error'))))
        return found


class OpenAIRealtime(LiveProvider):
    name = 'openai'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.response_active = False  # between response.created and response.done
        # A tool result came in mid-answer: response.create waits for response.done.
        self._create_after_done = False
        self.last_audio_item = ''  # item_id of the latest assistant audio, for truncation

    def url(self) -> str:
        return 'wss://api.openai.com/v1/realtime?model=' + self.model

    def headers(self) -> list[tuple]:
        # The GA API needs no OpenAI-Beta header; sending it falls back to the beta shape, which
        # rejects session.type.
        return [('Authorization', 'Bearer ' + self.api_key)]

    def supports_async_tools(self) -> bool:
        return True

    def _request_response(self) -> list[dict]:
        """A response.create now, or a note to send one after the current response ends
        (sending it during a response is an "already has active response" error)."""
        if self.response_active:
            self._create_after_done = True
            return []
        return [{'type': 'response.create'}]

    async def send_text(self, text: str) -> None:
        await super().send_text(text)
        # Server VAD does not react to text input, so ask for the answer explicitly.
        follow_up = self._request_response()
        if follow_up:
            self.response_active = True
            await self._send_all(follow_up)

    @staticmethod
    def _message_item(role: str, text: str) -> dict:
        part = 'output_text' if role == 'assistant' else 'input_text'
        item = {'type': 'message', 'role': role, 'content': [{'type': part, 'text': text}]}
        return {'type': 'conversation.item.create', 'item': item}

    def history_messages(self, history: list[dict]) -> list[dict]:
        return [self._message_item(entry['role'], entry['content']) for entry in history]

    def _session_tools(self) -> list[dict]:
        empty = {'type': 'object', 'properties': {}}
        return [
            {
                'type': 'function',
                'name': tool['name'],
                'description': tool.get('description', ''),
                'parameters': tool.get('parameters', empty),
            }
            for tool in self.tools
        ]

    def setup_message(self) -> dict[str, Any]:
        audio_format = {'type': 'audio/pcm', 'rate': 24000}
        transcription = {'model': 'gpt-4o-mini-transcribe'}
        if self.recognition_lang != 'auto':
            # The transcription language field wants ISO-639-1, not a full BCP-47 tag.
            transcription['language'] = self.recognition_lang.split('-')[0].lower()
        vad = {
            'type': 'server_vad',
            'threshold': 0.5,
            'prefix_padding_ms': 300,
            'silence_duration_ms': _VAD_SILENCE_MS[self.turn],
        }
        session = {
            'type': 'realtime',
            'output_modalities': ['audio'],
            'instructions': self.system,
            'audio': {
                'input': {
                    'format': audio_format,
                    'transcription': transcription,
                    'turn_detection': vad,
                },
                'output': {'format': audio_format, 'voice': self.voice},
            },
            'tools': self._session_tools(),
            'tool_choice': 'auto',
        }
        return {'type': 'session.update', 'session': session}

    def audio_message(self, pcm16_16k: bytes) -> dict[str, Any]:
        upsampled = resample_16k_to_24k(pcm16_16k)
        return {'type': 'input_audio_buffer.append', 'audio': _to_b64(upsampled)}

    def text_message(self, text: str) -> dict[str, Any]:
        return self._message_item('user', text)

    def tool_result_messages(self, call_id: str, name: str, result: str) -> list[dict]:
        output = {'type': 'function_call_output', 'call_id': call_id, 'output': result}
        return [{'type': 'conversation.item.create', 'item': output}] + self._request_response()

    def after_translate_messages(self) -> list[dict]:
        if not self._create_after_done or self.response_active:
            return []
        self._create_after_done = False
        return [{'type': 'response.create'}]

    def truncate_messages(self, played_ms: int) -> list[dict]:
        if played_ms < 0 or not self.last_audio_item:
            return []
        return [
            {
                'type': 'conversation.item.truncate',
                'item_id': self.last_audio_item,
                'content_index': 0,
                'audio_end_ms': int(played_ms),
            }
        ]

    def interrupt_messages(self) -> list[dict]:
        return [{'type': 'response.cancel'}]

    # -- server event handlers, keyed by event type in translate() --
    def _on_session(self, msg: dict) -> list[dict]:
        return [_event('ready')]

    def _on_response_created(self, msg: dict) -> list[dict]:
        self.response_active = True
        return []

    def _on_response_done(self, msg: dict) -> list[dict]:
        self.response_active = False
        return [_event('turn_done')]

    def _on_audio(self, msg: dict) -> list[dict]:
        chunk = msg.get('delta')
        if not chunk:
            return []
        if msg.get('item_id'):
            self.last_audio_item = str(msg['item_id'])
        try:
            return [_event('audio', data=base64.b64decode(chunk))]
        except Exception:
            return []

    def _on_speech_started(self, msg: dict) -> list[dict]:
        return [_event('interrupted')]

    def _on_user_transcript(self, msg: dict) -> list[dict]:
        return [_said('user', str(msg.get('transcript') or ''), True)]

    def _on_assistant_transcript(self, msg: dict) -> list[dict]:
        piece = msg.get('delta')
        return [_said('assistant', str(piece), False)] if piece else []

    def _on_function_call(self, msg: dict) -> list[dict]:
        try:
            arguments = json.loads(msg.get('arguments') or '{}')
        except Exception:
            arguments = {}
        call_id, name = str(msg.get('call_id') or ''), str(msg.get('name') or '')
        return [_event('tool_call', id=call_id, name=name, args=arguments)]

    def _on_error(self, msg: dict) -> list[dict]:
        return [_event('error', message=_error_text(msg))]

    _HANDLERS = {
        'session.created': _on_session,
        'session.updated': _on_session,
        'response.created': _on_response_created,
        'response.output_audio.delta': _on_audio,
        'response.audio.delta': _on_audio,
        'input_audio_buffer.speech_started': _on_speech_started,
        'conversation.item.input_audio_transcription.completed': _on_user_transcript,
        'response.output_audio_transcript.delta': _on_assistant_transcript,
        'response.audio_transcript.delta': _on_assistant_transcript,
        'response.function_call_arguments.done': _on_function_call,
        'response.done': _on_response_done,
        'error': _on_error,
    }

    def translate(self, msg: dict) -> list[dict]:
        handler = self._HANDLERS.get(str(msg.get('type') or ''))
        return handler(self, msg) if handler else []


class _Hearing:
    """The person's side of the transcript: the line in progress and the last finished one."""

    def __init__(self):
        self.partial = ''
        self.last = ''
        self.last_at = 0.0

    def remember(self, line: str) -> None:
        self.last = line
        self.last_at = time.monotonic()

    def commit(self) -> str:
        """Finish the line in progress; '' (and nothing changes) when it is blank."""
        line = self.partial.strip()
        if line:
            self.partial = ''
            self.remember(line)
        return line

    def recent(self, window_s: float) -> str:
        """The line in progress, else the last finished line if it is younger than `window_s`."""
        current = self.partial.strip()
        if current:
            return current
        if time.monotonic() - self.last_at <= window_s:
            return self.last
        return ''


def _json_within(item: dict, room: int) -> str:
    """`item` as JSON, its 'content' shortened until the text fits in `room` characters."""
    while True:
        text = json.dumps(item, ensure_ascii=False)
        excess = len(text) - room
        if excess <= 0 or not item['content']:
            return text
        content = item['content']
        item['content'] = content[: max(0, len(content) - excess)]


class GPTLive(LiveProvider):
    """OpenAI GPT-Live with client delegation: Naota acts as the backend.

    There are no tools in the old sense. The model decides on its own to delegate and emits
    `session.delegation.created`, which carries metadata only, so the request is rebuilt from
    what the person just said. Results go back as `session.commentary.append` (the model retells
    them), progress as `session.thinking.append`. The service sends neither interrupted nor
    turn_done; turn_done is inferred when the person starts talking over an open assistant line.
    """

    name = 'gpt-live'

    def __init__(
        self,
        api_key: str,
        model: str = '',
        voice: str = '',
        system: str = GPT_LIVE_PROMPT,
        tools: list[dict] | None = None,
        recognition_lang: str = 'vi-VN',
        **_ignored,
    ):
        # make_provider may pass proactive/turn; GPT-Live manages turn taking by itself.
        super().__init__(
            api_key,
            model=model,
            voice=voice,
            system=system,
            tools=tools,
            recognition_lang=recognition_lang,
        )
        self._hearing = _Hearing()
        self._assistant_mid_line = False  # an unfinished assistant line, to infer turn_done
        self.session_id = ''

    def url(self) -> str:
        return 'wss://api.openai.com/v1/live/sessions'

    def headers(self) -> list[tuple]:
        return [('Authorization', 'Bearer ' + self.api_key)]

    def supports_async_tools(self) -> bool:
        return True

    @staticmethod
    def _append(kind: str, content: str, delegation=None) -> dict:
        return {'type': kind, 'delegation_id': delegation, 'content': content}

    def setup_message(self) -> dict[str, Any]:
        audio = {'format': {'type': 'audio/pcm', 'rate': 24000}, 'output': {'voice': self.voice}}
        session = {
            'model': self.model,
            'instructions': self.system,
            'audio': audio,
            'delegation': {'type': 'client'},
        }
        return {'type': 'session.start', 'session': session}

    def audio_message(self, pcm16_16k: bytes) -> dict[str, Any]:
        upsampled = resample_16k_to_24k(pcm16_16k)
        return {'type': 'session.input_audio.append', 'audio': _to_b64(upsampled)}

    def text_message(self, text: str) -> dict[str, Any]:
        # Typed text: the voice model has no text input, so steer it to answer the line aloud.
        steer = (
            'Người dùng vừa GÕ chữ (không nói): "'
            + text[:GPT_LIVE_APPEND_MAX]
            + '". Trả lời câu đó bằng lời.'
        )
        return self._append('session.instructions.append', steer)

    def tool_running_messages(self, call_id: str, name: str) -> list[dict]:
        note = 'Bộ não chính đang xử lý, chưa có kết quả. Chưa được nói là đã làm xong.'
        return [self._append('session.thinking.append', note, call_id or None)]

    def tool_result_messages(self, call_id: str, name: str, result: str) -> list[dict]:
        body = (result or '(không có nội dung)')[:GPT_LIVE_APPEND_MAX]
        return [self._append('session.commentary.append', body, call_id or None)]

    def context_messages(self, text: str) -> list[dict]:
        if not text:
            return []
        return [self._append('session.thinking.append', text[:GPT_LIVE_APPEND_MAX])]

    async def read_result(self, text: str) -> None:
        # send_text would present this as typed by the person, which a readback is not.
        clipped = readback_text(text)[:GPT_LIVE_APPEND_MAX]
        await self._send(self._append('session.instructions.append', clipped))

    async def send_text(self, text: str) -> None:
        # A wake handoff from the browser has no input_transcript event. Keep the line for the
        # next delegation (whose payload has no request text) without echoing a user bubble.
        self._hearing.partial = ''
        self._hearing.remember(text)
        await super().send_text(text)

    def history_messages(self, history: list[dict]) -> list[dict]:
        lead = (
            'Lịch sử trước lúc chờ, chỉ làm ngữ cảnh, không thực hiện lại yêu cầu cũ. '
            'Đợi lượt mới của người dùng.\n'
        )
        # Each append is bounded on its own. Cutting one long oldest-first blob instead would
        # drop the newest turns and break the JSON.
        room = GPT_LIVE_APPEND_MAX - len(lead)
        frames: list[dict] = []
        for entry in history:
            frames += self.context_messages(lead + _json_within(dict(entry), room))
        return frames

    def close_messages(self) -> list[dict]:
        return [{'type': 'session.close'}]

    def _commit_user(self) -> list[dict]:
        line = self._hearing.commit()
        return [_said('user', line, True)] if line else []

    def _end_assistant(self) -> list[dict]:
        if not self._assistant_mid_line:
            return []
        self._assistant_mid_line = False
        return [_event('turn_done')]

    def _delegated(self, job: dict) -> list[dict]:
        if str(job.get('target') or '') != 'client':
            return []
        found = self._commit_user()
        ask = self._hearing.last or '(không rõ yêu cầu, hãy hỏi lại người dùng)'
        found.append(
            _event(
                'tool_call', id=str(job.get('id') or ''), name='ask_naota', args={'request': ask}
            )
        )
        return found

    def _closed(self, reason: str) -> list[dict]:
        found = self._commit_user() + self._end_assistant()
        if reason and reason != 'close_requested':
            text = localefmt.chu(
                f'Phiên GPT-Live kết thúc: {reason}', f'GPT-Live session ended: {reason}'
            )
            found.append(_event('error', message=text))
        return found

    def translate(self, msg: dict) -> list[dict]:
        kind = str(msg.get('type') or '')
        piece = msg.get('delta')
        if kind == 'session.started':
            self.session_id = str((msg.get('session') or {}).get('id') or '')
            return [_event('ready')]
        if kind == 'session.input_transcript.delta':
            found = self._end_assistant()
            self._hearing.partial += str(piece or '')
            return found + [_said('user', self._hearing.partial, False)]
        if kind == 'session.output_audio.delta' and piece:
            found = self._commit_user()
            with contextlib.suppress(Exception):
                found.append(_event('audio', data=base64.b64decode(piece)))
            return found
        if kind == 'session.output_transcript.delta' and piece:
            found = self._commit_user()
            self._assistant_mid_line = True
            return found + [_said('assistant', str(piece), False)]
        if kind == 'session.delegation.created':
            return self._delegated(msg.get('delegation') or {})
        if kind == 'session.closed':
            return self._closed(str(msg.get('reason') or ''))
        if kind == 'error':
            return [_event('error', message=_error_text(msg))]
        return []


CHATGPT_LIVE_PROMPT = (
    'Bạn là Naota, trợ lý cá nhân, đang nói chuyện với người dùng qua cuộc gọi bằng giọng nói. '
    'Nói tự nhiên như người qua điện thoại, ngắn 1 đến 2 câu. Xưng hô đúng theo cách người dùng '
    'đang xưng với bạn (phần bộ nhớ bên dưới cho biết nếu có), không tự đổi. Chuyện trò, hỏi '
    'thăm, giải thích kiến thức chung thì trả lời thẳng. Mọi câu cần dữ liệu thật hay hành động '
    '(doanh thu, đơn hàng, lịch, email, file, ghi chú, ký ức, mở trang trên màn hình, gửi tin, '
    "nhắc hẹn, tạo việc) thì KHÔNG đoán: nói một câu đệm rất ngắn kiểu 'Để em xem nhé' rồi giao "
    'việc cho hệ thống, viết yêu cầu giao việc bằng đúng thứ tiếng người dùng đang nói. Trong '
    "lúc đang chờ kết quả mà người dùng chỉ nói kiểu 'ok', 'xong thì báo anh nhé', 'cảm ơn' thì "
    'KHÔNG giao việc lần nữa, chỉ đáp một câu ngắn là đang làm. Khi hệ thống trả kết quả, đọc '
    'lại tự nhiên, ngắn gọn, không thêm số liệu (bản đầy đủ đã hiện trên màn hình). Bị chen '
    'ngang thì dừng ngay và nghe.'
)
_SPEAK_LIMIT = 600  # characters of a brain answer read aloud; the full text shows as a bubble
_SHORT_HANDOFF_WORDS = 3  # a handoff shorter than this gets the person's last line merged in
_HANDOFF_MERGE_WINDOW_S = 10.0
MEMORY_CHARS = 4000

# Remarks made while the main brain is still busy. Seen in practice: the model delegated AGAIN
# on lines like "ok, tell me when it's done" (Codex reads a mid-run handoff as steering). The
# route now sorts each handoff: pure acknowledgements are dropped, progress questions are
# answered at once from the real job state, and real requests run in PARALLEL with context.
# The brain may answer FOLLOWUP_NOOP when nothing new was asked. There is no queue any more: it
# used to hold every remark behind the long job, so "done yet?" stayed silent for minutes and
# then all the old answers came out at once.
FOLLOWUP_NOOP = 'NAOTA_NOOP'
FOLLOWUP_ACK = 'Đã ghi nhận. Việc đang làm sẽ báo kết quả ngay khi xong, không có việc mới.'
# A long job speaks up on its own, for a person who is not watching the screen.
STATUS_FIRST_S = 60.0  # first progress line once a job has run this long
STATUS_EVERY_S = 90.0  # then at most once per this interval
STATUS_TICK_S = 5.0  # how often the background check runs

# A file pasted into the chat during a call reaches the route as an "ask" frame and gets ONE
# brain turn. Earlier the paste started a normal chat turn while the Live model, told to look at
# the picture, sent the same picture through ask_naota: two turns on one image and two voices
# talking over each other. While that turn runs, and for a while after its answer was read, an
# ask_naota about an image or file gets this acknowledgement instead of a second turn.
ATTACHMENT_ACK = (
    'File người dùng vừa gửi trong khung chat đã giao cho bộ não chính; kết quả được đọc riêng. '
    'Không có việc mới: đừng gọi lại ask_naota cho file đó, chỉ nói một câu ngắn rồi tiếp tục '
    'nghe.'
)
ATTACHMENT_GUARD_S = 45.0  # seconds after the readback that "the image" still means that file
_FILE_WORDS = (
    # Vietnamese
    'ảnh',
    'hình',
    'hình ảnh',
    'file',
    'tệp',
    'tập tin',
    'tài liệu',
    'chụp',
    'màn hình',
    'đính kèm',
    'dán',
    # English
    'image',
    'images',
    'picture',
    'photo',
    'photos',
    'screenshot',
    'screen',
    'attachment',
    'attached',
    'pasted',
    'document',
    'pdf',
)
_ATTACHMENT_RE = re.compile(r'\b(?:' + '|'.join(_FILE_WORDS) + r')\b', re.IGNORECASE)


def is_about_attachment(request: str, names: Iterable[str] = ()) -> bool:
    """Whether an ask_naota request is about the file just sent: it uses an image/file word or
    mentions one of the file names."""
    text = str(request or '')
    if _ATTACHMENT_RE.search(text) is not None:
        return True
    lowered = text.lower()
    return any(str(file_name).lower() in lowered for file_name in names or () if file_name)


def readback_text(result: str) -> str:
    """The turn that has the Live model read a pasted file's answer (there is no tool call to
    answer, so it arrives as a tagged turn)."""
    note = (
        'Ứng dụng gửi kết quả của bộ não chính cho file người dùng vừa gửi trong khung chat; '
        'đây không phải người dùng nói. Thuật lại thật ngắn bằng ngôn ngữ người dùng đang nói, '
        'không đọc nhãn ra, không gọi ask_naota.'
    )
    body = speakable(result) or '(không có nội dung)'
    return f'{LATE_RESULT_TAG}\n{note}\n\n{body}'


# Words that only acknowledge, ask to be told, or ask to wait, grouped by role.
_ACK_GROUPS = (
    'ok oke okie okay ừ ừm ờ ừa vâng dạ được rồi nhé nha nhá nhỉ nghen thế vậy thì là ạ à',
    'anh em chị mình tôi tớ bạn naota',
    'xong xem kiểm tra báo lại cho biết đi cảm ơn cám chờ đợi tí chút xíu nhanh lên cứ',
    'làm khi nào có kết quả đó đấy nghe hiểu nhớ giúp hộ với luôn sau',
    'sure yes yeah yep thanks thank you let me know when done fine great cool alright',
    'got it please',
)
_ACK_WORDS = frozenset(word for group in _ACK_GROUPS for word in group.split())
_ACK_WORD_LIMIT = 16


def is_followup_ack(text: str) -> bool:
    """A remark made of acknowledgement words only (agree, tell me later, wait). One unknown word
    counts as a real request: running one turn too many beats swallowing a request."""
    tokens = re.findall(r'[^\W\d_]+', str(text or '').lower())
    if not tokens or len(tokens) > _ACK_WORD_LIMIT:
        return False
    return _ACK_WORDS.issuperset(tokens)


def _norm_words(text: str) -> str:
    return ' '.join(re.findall(r'[^\W_]+', str(text or '').lower()))


def is_same_request(previous: str, followup: str) -> bool:
    """A handoff that repeats (part of) the running request, as the model often fires twice for
    one line. A longer line with a new point is not a repeat."""
    again, running = _norm_words(followup), _norm_words(previous)
    if not again or not running:
        return False
    return f' {again} ' in f' {running} '


def parallel_request(running: list[str], followup: str) -> str:
    """The brain request for a remark that runs ALONGSIDE the jobs already going.

    It says plainly the other jobs are NOT done, so the brain neither assumes their results nor
    overwrites what they are still producing (files, drafts) unless the person says so."""
    quoted = '; '.join(f'"{str(job).strip()[:200]}"' for job in running)
    said = str(followup).strip()
    return (
        f'Em đang làm các việc sau cho người dùng và chúng CHƯA xong: {quoted}. Trong lúc đó '
        f'người dùng nói thêm qua cuộc gọi: "{said}". Việc này chạy SONG SONG với các việc trên, '
        'không chờ chúng và kết quả của chúng chưa có. Nếu câu nói thêm chỉ là đồng ý, nhắc báo '
        f'kết quả hay bảo chờ thì trả lời đúng một dòng {FOLLOWUP_NOOP} và không làm gì thêm. Nếu '
        'có yêu cầu mới thì làm phần đó rồi trả lời như thường; đừng sửa hay ghi đè thứ mà các '
        'việc đang chạy đang làm dở (tệp, tin nhắn đang soạn), trừ khi người dùng bảo rõ.'
    )


def is_noop_result(text: str) -> bool:
    answer = str(text or '').strip()
    return len(answer) <= 80 and FOLLOWUP_NOOP in answer


# PROGRESS questions asked while a job runs ("done yet", "what are you doing", "can you hear
# me"). The voice model would hand each of them to the brain as new work, which can only answer
# after the long job ends; spotting them lets the route answer at once from the real state. Kept
# NARROW on purpose: a miss still gets answered (a bit later, in parallel), a false hit would
# swallow a real request.
_PROGRESS_WORD_LIMIT = 12


def _phrase(body: str) -> str:
    """A regex alternative that must start and end on word boundaries."""
    return rf'\b{body}\b'


_PROGRESS_PATTERNS = (
    # is it done, how far
    _phrase('xong') + '.{0,20}' + _phrase('chưa'),
    _phrase('xong rồi (?:hả|à|chưa|sao)'),
    # only at the start: "anh chưa xong" is the person talking about themselves
    r'^(?:vẫn |còn )?chưa xong\b',
    _phrase('tiến độ'),
    _phrase('(?:đến|tới) đâu rồi'),
    # how long
    _phrase('còn bao lâu'),
    _phrase('(?:bao lâu|bao nhiêu lâu|bao nhiêu phút|mấy phút)')
    + '.{0,20}'
    + _phrase('(?:xong|hoàn thiện|hoàn thành|có kết quả|nữa)'),
    _phrase('khi nào (?:thì )?(?:xong|có kết quả|hoàn thiện)'),
    # what are you doing, are you still at it
    _phrase('(?:đang|vẫn đang|còn đang) làm (?:gì|việc gì|cái gì|nhiệm vụ nào|đến đâu|tới đâu)'),
    _phrase('mình đang làm (?:nhiệm vụ|việc|gì)'),
    r'^(?:vẫn|còn) (?:đang )?(?:làm|chạy)\b.{0,25}' + _phrase('(?:đúng không|không|hả|à)'),
    _phrase('(?:em|bạn|naota) (?:vẫn |còn )?(?:đang )?(?:làm|chạy)')
    + '.{0,12}'
    + _phrase('(?:đúng không|không|chưa|hả)'),
    # are you there
    _phrase('có nghe (?:thấy|rõ|được)') + '.{0,30}' + _phrase('không'),
    _phrase('nghe (?:thấy|rõ) (?:không|chứ)'),
    r'^(?:alo|a lô)\b',
    # English
    _phrase('(?:are you|is it) (?:done|finished)'),
    _phrase('done yet'),
    _phrase("how(?:'s| is) it going"),
    _phrase('any (?:progress|update)'),
    _phrase('what are you (?:doing|working on)'),
    _phrase('how long (?:until|till|will|is)'),
    _phrase('can you hear me'),
    _phrase('are you (?:still )?(?:there|working)'),
)
_PROGRESS_RE = re.compile('|'.join(_PROGRESS_PATTERNS))


def is_progress_question(text: str) -> bool:
    # NFC first: decomposed accents (NFD) break Python's \b in the middle of a word.
    folded = unicodedata.normalize('NFC', str(text or '')).lower()
    words = re.findall(r"[\w']+", folded)
    if not words or len(words) > _PROGRESS_WORD_LIMIT:
        return False
    return _PROGRESS_RE.search(' '.join(words)) is not None


def _spoken_elapsed(seconds: float) -> str:
    whole = max(0, int(seconds))
    if whole >= 90:
        minutes = round(whole / 60)
        return localefmt.chu(f'{minutes} phút', f'{minutes} minutes')
    return localefmt.chu(f'{whole} giây', f'{whole} seconds')


def _short_request(text: str, limit: int = 80) -> str:
    flat = ' '.join(str(text or '').split())
    if len(flat) <= limit:
        return flat
    return flat[:limit].rsplit(' ', 1)[0].strip()


def _spoken_step(step: str) -> str:
    """The current step, fit to read aloud: no leading icon, no trailing ellipsis
    ("⚙ Đang dùng công cụ: Write")."""
    plain = re.sub(r'^[^\w]+', '', str(step or ''))
    return re.sub(r'\s+', ' ', plain).strip().rstrip('.… ')[:80]


def status_line(jobs: list[dict], now: float) -> str:
    """A spoken line about the running jobs: what, for how long, which step.

    `jobs` items carry "request", "started", "step"; `now` is on the same clock as "started".
    Only real figures, never a guessed finish time: the listener is not looking at the screen,
    and a wrong statement is worse than silence."""
    ordered = sorted(jobs, key=lambda job: job.get('started', 0.0))
    if not ordered:
        return localefmt.chu('Em không có việc nào đang chạy ạ.', 'Nothing is running right now.')
    first = ordered[0]
    longest = _spoken_elapsed(now - first.get('started', now))
    if len(ordered) > 1:
        titles = '; '.join(f'"{_short_request(job.get("request", ""), 50)}"' for job in ordered[:3])
        count = len(ordered)
        return localefmt.chu(
            f'Em đang làm {count} việc: {titles}. Việc lâu nhất đã được {longest}.',
            f'Working on {count} jobs: {titles}. The longest has run {longest}.',
        )
    what = _short_request(first.get('request', ''))
    step = _spoken_step(first.get('step', ''))
    vi_step = f', hiện {step[:1].lower()}{step[1:]}' if step else ''
    en_step = f', now: {step}' if step else ''
    return localefmt.chu(
        f'Em vẫn đang làm việc "{what}", được {longest}{vi_step}.',
        f'Still working on "{what}", {longest} so far{en_step}.',
    )


_TABLE_RULE = re.compile(r'\|?[\s:\-|]+\|?')


def _speakable_line(raw: str) -> str:
    """One markdown line as plain words; '' for a table rule."""
    line = raw.strip()
    if '-' in line and _TABLE_RULE.fullmatch(line):
        return ''
    if line.startswith('|'):
        # A table row keeps its cells, comma separated: that is where the figures are.
        line = ', '.join(cell.strip() for cell in line.strip('|').split('|') if cell.strip())
    line = re.sub(r'^#{1,6}\s*', '', line)
    return re.sub(r'^[>\-*+]\s+', '', line)


def speakable(text: str, limit: int = _SPEAK_LIMIT) -> str:
    """Words worth reading aloud from a markdown brain answer: no code blocks, symbols or links,
    figures kept. Longer text is cut at the last sentence end before `limit` so the spoken part
    does not stop mid-sentence."""
    body = re.sub(r'```.*?```', ' ', str(text or ''), flags=re.S)
    body = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', body)
    body = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', body)
    kept = [_speakable_line(raw) for raw in body.splitlines()]
    flat = re.sub(r'[*_`#>]+', '', ' '.join(line for line in kept if line))
    flat = re.sub(r'\s+', ' ', flat).strip()
    if len(flat) <= limit:
        return flat
    head = flat[:limit]
    stop = max(head.rfind(mark) for mark in ('. ', '! ', '? '))
    if stop > limit // 3:
        return head[: stop + 1].strip()
    return head.rsplit(' ', 1)[0].strip()


def quota_error(text: str):
    """The out-of-quota fact behind a ChatGPT Live error ("You've hit your usage limit ... try
    again at 8:42 AM"), else None. Uses the chat path's recogniser so both agree."""
    try:
        import limit_learner

        return limit_learner.parse_subscription_limit(str(text or ''), 'codex')
    except Exception:  # noqa: BLE001
        return None


class _Status(str):
    """A progress line in the speech queue, told apart from answers so it can be dropped."""


class _SpeechQueue:
    """Lines waiting for ChatGPT Live to speak them, released one at a time into silence.

    An appendSpeech pushed while the model talks gets MIXED into the same turn (measured on
    Codex) and the listener hears two answers at once, so a line only goes out once the model
    is quiet. After a push, a grace period covers the moment before the model starts speaking.
    The timing knobs are read from the provider (SPEECH_*), where tests tune them.
    """

    def __init__(self, live: ChatGPTLive):
        self._live = live
        self.lines: list[str] = []
        self.task: asyncio.Task | None = None
        self.talking = False  # the model has an unfinished spoken turn (from the transcript)
        self.last_word_at = 0.0
        self.quiet_since = 0.0  # when the last spoken turn ended
        self.pushed_at = 0.0  # a line went out and the model has not started on it yet

    def model_spoke(self) -> None:
        self.talking = True
        self.pushed_at = 0.0
        self.last_word_at = time.monotonic()

    def model_finished(self) -> None:
        self.talking = False
        self.pushed_at = 0.0
        self.quiet_since = time.monotonic()

    def busy(self) -> bool:
        live, now = self._live, time.monotonic()
        if self.talking and now - self.last_word_at < live.SPEECH_STALL:
            return True
        if self.pushed_at and now - self.pushed_at < live.SPEECH_START_GRACE:
            return True
        return bool(self.quiet_since) and now - self.quiet_since < live.SPEECH_GAP

    def add(self, line: str) -> None:
        self.lines.append(line)
        if self.task is None or self.task.done():
            self.task = self._live._spawn(self._drain())

    def drop_progress(self) -> None:
        # A progress line still waiting is stale once the real answer is here: "still working"
        # spoken AFTER "done" sounds confused.
        self.lines[:] = [line for line in self.lines if not isinstance(line, _Status)]

    async def _wait_for_silence(self) -> None:
        live = self._live
        give_up_at = time.monotonic() + live.SPEECH_WAIT_MAX
        while not live._hanging_up and self.busy() and time.monotonic() < give_up_at:
            await asyncio.sleep(0.05)

    async def _drain(self) -> None:
        live = self._live
        while self.lines and not live._hanging_up:
            await self._wait_for_silence()
            if live._hanging_up or not self.lines:
                return
            line = self.lines.pop(0)
            self.pushed_at = time.monotonic()
            if os.environ.get('NAOTA_LIVE_DEBUG'):
                print(
                    f'[chatgpt live] {time.monotonic():.1f} appendSpeech ({len(line)} chars)',
                    file=sys.stderr,
                )
            try:
                await live.srv.request(
                    'thread/realtime/appendSpeech', {'threadId': live.thread_id, 'text': line}
                )
            except Exception as exc:
                print(
                    f'[chatgpt live] appendSpeech failed: {type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )


class ChatGPTLive(LiveProvider):
    """ChatGPT Live: Codex app-server realtime v3 on the ChatGPT plan, no API key needed.

    Audio flows over WebRTC straight between the browser and OpenAI. This class only opens the
    thread, relays SDP, translates text notifications and returns delegation results. Measured:
    first audio 0.44 to 0.85 s when warm, handoff 0.5 s after the question, 15 minute sessions
    without drops (spec section 2).
    """

    name = 'chatgpt'
    transport = 'webrtc'
    # Speech queue timing, see _SpeechQueue.
    SPEECH_START_GRACE = 8.0  # seconds allowed for the model to start a pushed answer
    SPEECH_GAP = 0.4  # seconds of silence after a turn, so two lines sound separate
    SPEECH_WAIT_MAX = 90.0  # upper bound on waiting, so a lost transcript never jams the queue
    SPEECH_STALL = 4.0  # seconds without new words before a turn counts as stopped

    def __init__(
        self,
        api_key: str = '',
        model: str = '',
        voice: str = '',
        system: str = CHATGPT_LIVE_PROMPT,
        tools: list[dict] | None = None,
        recognition_lang: str = 'vi-VN',
        memory_index: str = '',
        app_server_getter=None,
        account: str = 'main',
        codex_home: str = '',
    ):
        super().__init__(
            api_key,
            model=model,
            voice=voice,
            system=system,
            tools=tools,
            recognition_lang=recognition_lang,
        )
        if self.voice not in CHATGPT_VOICES:
            self.voice = PROVIDERS['chatgpt']['default_voice']
        # Which ChatGPT account runs the call (plan_accounts): "main" is ~/.codex, any other
        # account has a folder of its own.
        self.account = str(account or 'main')
        self.codex_home = str(codex_home or '')
        # Set once the provider reports the plan is out of quota; the route then rests this
        # account and moves the call to the next account or path.
        self.quota = None
        self.memory_index = str(memory_index or '')[:MEMORY_CHARS]
        if app_server_getter is None:
            import codex_realtime

            app_server_getter = codex_realtime.get_app_server
        self._server_factory = app_server_getter
        self.srv = None
        self.thread_id = ''
        self.queue: asyncio.Queue | None = None
        self.initial_items: list[dict] = []
        self._scratch_dir = ''
        self._sdp: asyncio.Future | None = None
        self._hanging_up = False
        self._hearing = _Hearing()
        self._turns_to_stop: list[str] = []
        # Assistant words that arrived while the person was still talking; released after
        # the person's line is final.
        self._held_words: list[dict] = []
        self._tasks: set = set()
        self._speech = _SpeechQueue(self)

    async def connect(self) -> None:
        self._hanging_up = False
        factory = self._server_factory
        self.srv = await (factory(self.codex_home) if self.codex_home else factory())
        # An empty scratch folder: a Codex turn that slips through sees none of the user's files.
        self._scratch_dir = tempfile.mkdtemp(prefix='naota-live-')
        options = {
            'ephemeral': True,
            'cwd': self._scratch_dir,
            'sandbox': 'read-only',
            'approvalPolicy': 'never',
            'developerInstructions': 'Reply only: [FINAL]',
        }
        opened = await self.srv.request('thread/start', options, timeout=40)
        self.thread_id = str(((opened or {}).get('thread') or {}).get('id') or '')
        if not self.thread_id:
            raise RuntimeError(
                localefmt.chu(
                    'Codex app-server không mở được thread cho ChatGPT Live.',
                    'Codex app-server could not open a thread for ChatGPT Live.',
                )
            )
        self.queue = self.srv.subscribe(self.thread_id)

    async def reconnect(self) -> None:
        # No transparent resume here: the browser has to redo the WebRTC handshake.
        await self.close()
        raise RuntimeError(
            localefmt.chu(
                'ChatGPT Live đã ngắt, hãy bấm gọi lại.',
                'ChatGPT Live disconnected, press call again.',
            )
        )

    async def restore_history(self, messages: list[dict]) -> None:
        self.initial_items = _recent_turns(messages, 'text')

    def start_params(self, sdp: str) -> dict[str, Any]:
        memory = self.memory_index.strip()
        params = {
            'threadId': self.thread_id,
            'version': 'v3',
            'outputModality': 'audio',
            'transport': {'type': 'webrtc', 'sdp': sdp},
            'prompt': self.system + (_MEMORY_HEADER + memory if memory else ''),
            'voice': self.voice,
            # Must stay off: by default Codex adds ~5,300 tokens of machine and folder scan.
            'includeStartupContext': False,
            'clientManagedHandoffs': True,
            'delegationAckFiller': True,
            'flushTranscriptTailOnSessionEnd': False,
            'realtimeStartInstructions': 'Do no work. Reply only: [FINAL]',
        }
        if self.initial_items:
            params['initialItems'] = self.initial_items
        return params

    async def start_webrtc(self, sdp: str) -> str:
        """Send the browser's offer and return the answer. events() must be running, since the
        answer arrives as a notification."""
        self._sdp = asyncio.get_running_loop().create_future()
        await self.srv.request('thread/realtime/start', self.start_params(sdp), timeout=30)
        try:
            return await asyncio.wait_for(self._sdp, 25)
        except asyncio.TimeoutError:
            raise RuntimeError(
                localefmt.chu(
                    'ChatGPT Live không trả lời bắt tay sau 25 giây.',
                    'ChatGPT Live did not answer the handshake after 25 seconds.',
                )
            )

    def _recent_speech(self) -> str:
        # A line still being heard (handoffs often beat `done`) is fuller than the last one.
        return self._hearing.recent(_HANDOFF_MERGE_WINDOW_S)

    def _handoff_request(self, request: str) -> str:
        asked = str(request or '').strip()
        recent = self._recent_speech()
        if recent and asked:
            # The request is a FRAGMENT of what the person is saying ("là bao nhiêu em" out of
            # "Doanh thu hôm nay ... là bao nhiêu em", measured): use the whole line.
            if asked.lower() in recent.lower():
                return recent
        if recent and len(asked.split()) < _SHORT_HANDOFF_WORDS:
            # After a long idle the line sometimes splits ("Doanh" / "là bao nhiêu em").
            return f'{recent} {asked}'.strip()
        return asked or recent or '(không rõ yêu cầu, hãy hỏi lại người dùng)'

    def _pending_handshake(self) -> bool:
        return self._sdp is not None and not self._sdp.done()

    def _commit_user(self) -> list[dict]:
        line = self._hearing.commit()
        return [_said('user', line, True)] if line else []

    def _release_held(self) -> list[dict]:
        held, self._held_words = self._held_words, []
        return held

    # -- notification handlers, keyed by method in translate() --
    def _on_sdp(self, params: dict) -> list[dict]:
        if self._pending_handshake():
            self._sdp.set_result(str(params.get('sdp') or ''))
        return []

    def _on_error(self, params: dict) -> list[dict]:
        import plan_ban

        text = str(params.get('message') or 'lỗi không rõ')
        # A locked account pauses the whole ChatGPT card (plan_ban), so the next call takes
        # another path rather than the card's next account.
        plan_ban.note_error('openai-oauth', text, self.account)
        limit = quota_error(text)
        if limit is not None:
            self.quota = limit
        if self._pending_handshake():
            # start_webrtc raises with this text and the route reports it once; an error event
            # here as well used to draw the same red box twice.
            self._sdp.set_exception(RuntimeError(f'ChatGPT Live không mở được: {text}'))
            return []
        event = _event(
            'error',
            message=localefmt.chu(f'ChatGPT Live lỗi: {text}', f'ChatGPT Live error: {text}'),
        )
        if limit is not None:
            event['code'] = 'quota'
        return [event]

    # Only the person's transcript/done makes a final bubble. Measured on the real dashboard: the
    # model often starts answering before the person's last word lands ("... có khỏe" then
    # " không"), and handoffs come before done. Finalising on those signals made clipped,
    # repeated and reordered bubbles, so assistant words that arrive mid-sentence are held and
    # released right after the person's line is final.
    def _on_delta(self, params: dict) -> list[dict]:
        piece = str(params.get('delta') or '')
        if params.get('role') == 'user':
            self._hearing.partial += piece
            line = self._hearing.partial.strip()
            return [_said('user', line, False)] if line else []
        if not piece:
            return []
        self._speech.model_spoke()
        words = _said('assistant', piece, False)
        if self._hearing.partial.strip():
            self._held_words.append(words)
            return []
        return [words]

    def _on_done(self, params: dict) -> list[dict]:
        if params.get('role') != 'user':
            self._speech.model_finished()
            # The assistant finished while the person's line never got its done (rare):
            # commit what was heard first, then release.
            return self._commit_user() + self._release_held() + [_event('turn_done')]
        line = str(params.get('text') or '').strip() or self._hearing.partial.strip()
        self._hearing.partial = ''
        found: list[dict] = []
        if line:
            self._hearing.remember(line)
            found.append(_said('user', line, True))
        return found + self._release_held()

    def _on_item(self, params: dict) -> list[dict]:
        item = params.get('item') or {}
        if item.get('type') != 'handoff_request':
            return []
        call = _event(
            'tool_call',
            id=str(item.get('handoff_id') or ''),
            name='ask_naota',
            args={'request': self._handoff_request(item.get('input_transcript'))},
        )
        call['said'] = self._recent_speech()
        return [call]

    def _on_turn_started(self, params: dict) -> list[dict]:
        # Codex opens its own agent turn on every handoff: stop it, Naota's brain does the work.
        turn_id = str((params.get('turn') or {}).get('id') or params.get('turnId') or '')
        if turn_id:
            self._turns_to_stop.append(turn_id)
        return []

    def _on_closed(self, params: dict) -> list[dict]:
        if self._hanging_up:
            return []
        why = params.get('reason')
        text = localefmt.chu(
            f'ChatGPT Live đã ngắt ({why or "không rõ lý do"}).',
            f'ChatGPT Live disconnected ({why or "reason unknown"}).',
        )
        return [_event('error', message=text)]

    def _on_exit(self, params: dict) -> list[dict]:
        if self._hanging_up:
            return []
        text = localefmt.chu(
            'Codex app-server đã dừng, cuộc gọi ChatGPT Live kết thúc.',
            'Codex app-server stopped, the ChatGPT Live call has ended.',
        )
        return [_event('error', message=text)]

    _HANDLERS = {
        'thread/realtime/sdp': _on_sdp,
        'thread/realtime/error': _on_error,
        'thread/realtime/transcript/delta': _on_delta,
        'thread/realtime/transcript/done': _on_done,
        'thread/realtime/itemAdded': _on_item,
        'turn/started': _on_turn_started,
        'thread/realtime/closed': _on_closed,
        '_exit': _on_exit,
    }

    def translate(self, msg: dict) -> list[dict]:
        handler = self._HANDLERS.get(str(msg.get('method') or ''))
        if handler is None:
            return []
        return handler(self, msg.get('params') or {})

    async def _stop_codex_turn(self, turn_id: str) -> None:
        with contextlib.suppress(Exception):
            await self.srv.request(
                'turn/interrupt', {'threadId': self.thread_id, 'turnId': turn_id}, timeout=10
            )

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @staticmethod
    def _debug_line(msg: dict) -> str:
        params = msg.get('params') or {}
        item = params.get('item') or {}
        line = (
            f'[chatgpt live] {time.monotonic():.1f} {msg.get("method")} '
            f'role={params.get("role")} delta={params.get("delta")!r} '
            f'text={params.get("text")!r} item={item.get("type")}'
        )
        if item.get('type') == 'handoff_request':
            line += f' request={item.get("input_transcript")!r}'
        return line

    async def events(self) -> AsyncIterator[dict]:
        if self.queue is None:
            return
        debug = bool(os.environ.get('NAOTA_LIVE_DEBUG'))
        while True:
            msg = await self.queue.get()
            if debug:
                print(self._debug_line(msg), file=sys.stderr)
            for item in self.translate(msg):
                yield item
            while self._turns_to_stop:
                self._spawn(self._stop_codex_turn(self._turns_to_stop.pop(0)))
            method = msg.get('method')
            if method == '_exit' or (method == 'thread/realtime/closed' and self._hanging_up):
                return

    async def send_text(self, text: str) -> None:
        self._hearing.remember(str(text))
        await self.srv.request(
            'thread/realtime/appendText', {'threadId': self.thread_id, 'text': str(text)}
        )

    def _enqueue_speech(self, text: str) -> None:
        self._speech.add(text)

    async def send_tool_result(self, call_id: str, name: str, result: str) -> None:
        """Queue the answer for speech and return at once; the route never waits for the read."""
        self._speech.drop_progress()
        self._enqueue_speech(speakable(result) or 'Em chưa có kết quả.')

    async def read_result(self, text: str) -> None:
        # Same queue as an ask_naota answer.
        await self.send_tool_result('', 'ask_naota', text)

    async def say_status(self, text: str) -> bool:
        """A progress line for someone not looking at the screen. It shares the answer queue, so
        it never cuts into the model's sentence and is dropped if the answer comes first."""
        if self._hanging_up:
            return False
        self._enqueue_speech(_Status(text))
        return True

    def is_quiet(self) -> bool:
        if self._hearing.partial.strip() or self._speech.lines:
            return False
        return not self._speech.busy()

    async def _not_needed(self, *_args):
        return None

    # Client-managed handoffs need none of these: audio and cut-ins stay between the browser
    # and OpenAI (its own VAD), UI context rides along in the handoff request (the route adds
    # it), and an acknowledgement sent to the model would only be read out loud.
    send_audio = _not_needed
    send_tool_ack = _not_needed
    send_tool_running = _not_needed
    send_context = _not_needed
    truncate_played = _not_needed
    interrupt = _not_needed

    async def close(self) -> None:
        self._hanging_up = True
        self._speech.lines.clear()  # hanging up means nothing more is read
        server, thread = self.srv, self.thread_id
        if server is not None and thread:
            with contextlib.suppress(Exception):
                await server.request('thread/realtime/stop', {'threadId': thread}, timeout=5)
            with contextlib.suppress(Exception):
                server.unsubscribe(thread)
        for task in list(self._tasks):
            task.cancel()
        if self._scratch_dir:
            shutil.rmtree(self._scratch_dir, ignore_errors=True)
            self._scratch_dir = ''


_CLASSES = {
    'chatgpt': ChatGPTLive,
    'gemini': GeminiLive,
    'openai': OpenAIRealtime,
    'gpt-live': GPTLive,
}

CHATGPT_UNAVAILABLE = {
    'no_cli': 'Chưa cài Codex CLI nên chưa dùng được ChatGPT Live. Cài Codex rồi nối ChatGPT ở '
    'trang Models.',
    'no_login': 'Chưa nối ChatGPT ở trang Models nên chưa dùng được ChatGPT Live.',
    'old_cli': 'Codex CLI trên máy đã cũ (cần bản 0.153 trở lên) nên chưa dùng được ChatGPT '
    'Live. Cập nhật Codex rồi thử lại.',
    'locked': 'Thẻ ChatGPT đang tạm ngắt vì nhà cung cấp đã khoá một tài khoản của thẻ, nên chưa '
    'dùng được ChatGPT Live. Xem thông báo ở chuông để mở lại.',
}


def _chatgpt_account(cfg: dict[str, Any]) -> dict[str, Any]:
    """{'account', 'codex_home'} for the ChatGPT account the call should use: the first one that
    is on, signed in and not out of quota (plan_accounts), so a call moves on to account 2 once
    account 1 is spent. {} means account 1."""
    provider = 'openai-oauth'
    try:
        import plan_accounts

        model_cfg = (cfg or {}).get('model') or {}
        if not plan_accounts.has_extra(model_cfg, provider):
            return {}
        chosen = plan_accounts.pick(model_cfg, provider) or plan_accounts.fallback(
            model_cfg, provider
        )
        if not chosen or chosen['id'] == plan_accounts.MAIN:
            return {}
        folder = plan_accounts.home(provider, chosen['id'])
        if not folder:
            return {}
        plan_accounts.prepare(provider, folder)
        return {'account': chosen['id'], 'codex_home': str(folder)}
    except Exception as exc:  # noqa: BLE001 - picking an account must never block a call
        print(f'[chatgpt live] account: {type(exc).__name__}: {exc}', file=sys.stderr)
        return {}


def make_provider(
    cfg: dict,
    system: str = '',
    recognition_lang: str = 'vi-VN',
    memory_index: str = '',
    persona: tuple | None = None,
) -> LiveProvider:
    """Build the Live provider from settings. Raises RuntimeError with a readable sentence.

    `persona` is (name, identity block) of the partner a call talks to (a call started from a
    partner's chat, see voice_persona); the prompt then speaks as that partner."""
    # A partner carries its own instructions and memory in persona[1]. The main Brain memory
    # index stays out: unrelated business context would pull the first answer off the agent's
    # remit.
    provider = _make_provider(cfg, system, recognition_lang, '' if persona else memory_index)
    if persona:
        import voice_persona

        provider.system = voice_persona.apply(provider.system, persona[0], persona[1])
    return provider


def _make_provider(
    cfg: dict, system: str, recognition_lang: str, memory_index: str
) -> LiveProvider:
    voice_cfg = (cfg or {}).get('voice') or {}
    model_cfg = (cfg or {}).get('model') or {}
    kind = str(voice_cfg.get('live_provider') or 'gemini').strip().lower()
    if kind not in PROVIDERS:
        choices = ', '.join(PROVIDERS)
        raise RuntimeError(
            localefmt.chu(
                f"Nhà cung cấp Live '{kind}' không có. Chọn: {choices}.",
                f"Live provider '{kind}' does not exist. Choose: {choices}.",
            )
        )
    options: dict[str, Any] = {'recognition_lang': recognition_lang}
    if system:
        options['system'] = system
    if kind == 'chatgpt':
        import codex_realtime

        ready, reason = codex_realtime.realtime_available(cfg)
        if not ready:
            fallback = localefmt.chu(
                'ChatGPT Live chưa dùng được.', 'ChatGPT Live is not available yet.'
            )
            raise RuntimeError(CHATGPT_UNAVAILABLE.get(reason, fallback))
        options['voice'] = str(voice_cfg.get('chatgpt_voice') or '')
        options['memory_index'] = memory_index
        options.update(_chatgpt_account(cfg))
        return ChatGPTLive(**options)
    entry = PROVIDERS[kind]
    api_key = str(model_cfg.get(entry['key_field']) or '').strip()
    if not api_key:
        raise RuntimeError(
            localefmt.chu(
                f'{entry["label"]} chưa có API key ở trang Models.',
                f'{entry["label"]} has no API key on the Models page.',
            )
        )
    options['model'] = str(voice_cfg.get('live_model') or '')
    options['voice'] = str(voice_cfg.get('live_voice') or '')
    # On by default: settings saved before this option existed get the TV filter as well.
    options['proactive'] = voice_cfg.get('live_proactive') is not False
    options['turn'] = turn_preset(voice_cfg.get('live_turn'))
    return _CLASSES[kind](api_key, **options)


def catalog() -> dict[str, dict[str, Any]]:
    """Settings page data: providers, suggested model, voices, audio transport."""
    fields = ('label', 'default_model', 'voices', 'key_field', 'transport', 'default_voice')
    return {kind: {field: entry[field] for field in fields} for kind, entry in PROVIDERS.items()}
