"""The owner's control channels on Slack, WhatsApp, Discord and Lark/Feishu.

A "control channel" is where the owner talks to Naota itself (the full brain, tools, background
work), the way the Telegram and Zalo control bots work. Bots that face customers live elsewhere
(`chatbot_runtime` plus `channels/`).

One class serves all four instead of a third and fourth copy of the Zalo code in main.py: the
pairing queue, the prefix on chat ids, the restart/status/allow/test endpoints and the path that
sends a result back follow the same rules on every channel. Only the transport and the shape of
the settings differ.

Access FAILS CLOSED, like Zalo and unlike Telegram: an empty allow-list lets nobody in. A
stranger who writes receives a 4-digit pairing code and waits in a queue; the owner approves
them with one click on the Admin channels page. The allow-list holds a Slack USER id (U...), a
WhatsApp phone number, a Discord user id or a Lark open_id (ou_...).

Each channel also DESCRIBES its settings (`plain`, `secrets`), so main.py can mask, save and
restart every channel in one loop instead of one branch per platform."""

from __future__ import annotations

import importlib
import secrets
import sys
import time
from collections.abc import Callable
from pathlib import Path

import localefmt
from bot_gateway import parse_chat_ids

_MINUTE = 60
QUEUE_MAX = 20  # strangers waiting for approval at the same time
QUEUE_TTL = 30 * _MINUTE  # how long a pairing request stays in the queue
QUEUE_REMIND = 10 * _MINUTE  # the shortest gap between two refusals to the same person


def _settings_function(deps: dict, name: str):
    """deps[name] once wired; before that (tests, or a call ahead of startup) the config one."""
    wired = deps.get(name)
    if wired is not None:
        return wired
    import config as app_config

    return getattr(app_config, name)


class OwnerChannel:
    """One control channel: its settings section, its pairing queue and its running transport.

    The four module-level instances below are the only ones; main.py wires them at startup
    (`wire`) and drives them through restart/status/allow/test/send_to."""

    def __init__(
        self,
        key: str,
        label: str,
        prefix: str,
        transport: Callable,
        credentials: Callable[[dict], object],
        required: tuple,
        id_label: tuple,
        plain: dict[str, Callable] | None = None,
        secret_fields: tuple = (),
        trust_turn_ids: bool = False,
    ):
        # Settings section and channel name ("slack", "whatsapp"...), shown name, and the
        # owner_chat prefix ("slack:", "whatsapp:"...).
        self.key = key
        self.label: str = label
        self.prefix = prefix
        self._transport = transport  # () -> the transport class
        self._credentials = credentials  # settings section -> the transport's token argument
        self.required = required  # settings fields that must be filled in before starting
        self.id_label = id_label  # (vi, en): what the allow-list holds, used in messages
        # Settings fields. Plain ones are echoed back to the form (each with a normaliser);
        # secrets are masked on read and only replaced when a new value arrives.
        self.plain: dict[str, Callable] = dict(plain or {})
        self.secret_fields: tuple = tuple(secret_fields)
        # The allow-list holds PEOPLE, yet a turn's chat id can be a channel or DM id (Slack D...,
        # a Discord channel, a Lark oc_...). Ids the turn produced itself are trusted for replies.
        self.trust_turn_ids: bool = bool(trust_turn_ids)
        self.bot: object | None = None
        self.queue: dict[str, dict] = {}
        self.deps: dict[str, Callable] = {}

    # ----- wiring -----

    def wire(self, **deps):
        """Hooks from main.py: answer, command, stt, brain_root_for, read_settings and
        update_settings."""
        self.deps.update(deps)

    def idl(self) -> str:
        vi, en = self.id_label
        return localefmt.chu(vi, en)

    def cfg(self) -> dict:
        settings = _settings_function(self.deps, 'read_settings')()
        return settings.get(self.key) or {}

    def allowed(self, c: dict | None = None) -> list:
        section = self.cfg() if c is None else c
        return parse_chat_ids(section.get('allow'))

    def configured(self, c: dict | None = None) -> bool:
        section = self.cfg() if c is None else c
        return all(str(section.get(field) or '').strip() for field in self.required)

    def _usable(self, section: dict) -> bool:
        return bool(section.get('enabled') and self.configured(section))

    def running(self) -> bool:
        task = self.bot._task if self.bot else None
        return bool(task and not task.done())

    # ----- pairing -----

    def _sender_id(self, meta) -> str:
        """The id checked against the allow-list: the sender, not the chat."""
        details = meta or {}
        return str(details.get('user_id') or details.get('chat_id') or '').strip()

    def _drop_expired(self):
        oldest = time.time() - QUEUE_TTL
        expired = [who for who, entry in self.queue.items() if entry.get('ts', 0) < oldest]
        for who in expired:
            del self.queue[who]

    def _pairing_reply(self, code: str) -> str:
        vietnamese = (
            'Bạn chưa được cấp quyền dùng Naota này.',
            f'Mã ghép nối của bạn: {code}',
            'Đưa mã này cho chủ máy để họ cho phép ở trang Kênh Admin.',
        )
        english = (
            'You are not allowed to use this Naota yet.',
            f'Your pairing code: {code}',
            'Give this code to the owner so they can allow you on the Admin channels page.',
        )
        return localefmt.chu('\n'.join(vietnamese), '\n'.join(english))

    def _seen_again(self, entry: dict, name: str) -> str:
        """A queued stranger wrote again: count it, and repeat the code at most every 10 min."""
        entry['ts'] = time.time()
        entry['lan'] = entry.get('lan', 0) + 1
        entry['ten'] = name or entry.get('ten', '')
        remind = time.time() - entry.get('nhac', 0) >= QUEUE_REMIND
        if remind:
            entry['nhac'] = time.time()
        # At most one refusal every 10 minutes, so nobody can flood the queue.
        return self._pairing_reply(entry['ma']) if remind else ''

    def _enqueue_stranger(self, meta) -> str:
        """Queue a stranger for pairing; the text to send back ("" means say nothing)."""
        self._drop_expired()
        who = self._sender_id(meta)
        return self._register(who, meta or {}) if who else ''

    def _register(self, who: str, details: dict) -> str:
        """Add `who` to the queue, or refresh their entry, and give the refusal to send."""
        name = str(details.get('user_name') or '')[:80]
        known = self.queue.get(who)
        if known:
            return self._seen_again(known, name)
        self._make_room()
        code = str(secrets.randbelow(9000) + 1000)
        stamp = time.time()
        self.queue[who] = dict(chat_id=who, ten=name, ma=code, ts=stamp, nhac=stamp, lan=1)
        return self._pairing_reply(code)

    def _make_room(self):
        """A full queue drops the request that has waited quietest the longest."""
        full = len(self.queue) >= QUEUE_MAX
        if full:
            stalest = min(self.queue, key=lambda queued: self.queue[queued].get('ts', 0))
            self.queue.pop(stalest, None)

    def precheck(self, text, meta):
        known_person = self._sender_id(meta) in self.allowed()
        return None if known_person else {'reply': self._enqueue_stranger(meta)}

    # ----- turns -----

    async def answer(self, text, meta=None, progress=None, channel=None, bot=None):
        """Prefix the chat id before the shared core sees it: that id is the session key, the
        brain key and the `owner_chat` background results are routed by. The transport keeps the
        raw id it needs for replying."""
        details = dict(meta or {})
        raw = str(details.get('chat_id') or '').strip()
        details['chat_id'] = self.prefix + raw if raw else 'default'
        return await self.deps['answer'](text, details, progress, channel=self.key, bot=bot)

    def inbox_dir(self, chat=None):
        root = self.deps['brain_root_for'](f'{self.prefix}{chat or ""}')
        folder = Path(root, 'inbox', self.key)
        return str(folder)

    def _discard_bot(self):
        """Stop the running transport, if any, logging (not raising) a failure, and forget it."""
        current = self.bot
        if current:
            try:
                current.stop()
            except Exception as error:
                print(f'[{self.key} stop] {error}', file=sys.stderr)
            self.bot = None

    def restart(self) -> bool:
        self._discard_bot()
        section = self.cfg()
        if self._usable(section):
            hooks = self.deps
            transport_class = self._transport()
            # No allow-list for the transport: `precheck` deals with strangers and hands out codes.
            started = transport_class(
                self._credentials(section),
                '',
                self.answer,
                hooks.get('command'),
                download_dir=self.inbox_dir,
                precheck_fn=self.precheck,
                stt_fn=hooks.get('stt'),
            )
            self.bot = started
            started.start()
        return self.bot is not None

    def stop(self):
        current = self.bot
        if current:
            current.stop()
            self.bot = None

    # ----- API helpers -----

    def status(self) -> dict:
        section = self.cfg()
        self._drop_expired()
        transport = self.bot
        waiting = sorted(self.queue.values(), key=lambda entry: entry.get('ts', 0), reverse=True)
        return dict(
            enabled=bool(section.get('enabled')),
            configured=self.configured(section),
            allow=section.get('allow', ''),
            allow_ids=self.allowed(section),
            running=self.running(),
            status=transport.status if transport else 'off',
            last_error=(transport.last_error if transport else '') or '',
            bot_name=(transport.bot_username if transport else '') or '',
            loi_danh_tinh=(getattr(transport, 'loi_danh_tinh', '') if transport else '') or '',
            cho=waiting,
        )

    def allow(self, who: str, on: bool) -> list:
        person = str(who or '').strip()
        if on and person:
            people = self.allowed()
            if person not in people:
                people.append(person)
            # A PARTIAL update. This used to hand just this piece to write_settings, which
            # replaces the whole file: allowing one person wiped domains, passwords and API keys.
            patch = {self.key: {'allow': ', '.join(people)}}
            _settings_function(self.deps, 'update_settings')(patch)
        self.queue.pop(person, None)
        return self.allowed()

    def _one_shot_transport(self):
        """A throwaway transport that sends a single message: it opens no socket and registers
        nothing."""
        section = self.cfg()
        if self._usable(section):
            transport_class = self._transport()
            return transport_class(self._credentials(section), '', None, giau_trang_thai=True)
        return None

    async def send_to(self, chat_id, text) -> tuple:
        """Send a background result to `chat_id` (the raw id, prefix already removed). An empty
        id, or one outside the allow-list, is refused, like Telegram and Zalo."""
        sender = self._one_shot_transport()
        if not sender:
            name = self.label
            return False, localefmt.chu(
                f'Kênh {name} chưa bật hoặc thiếu thông tin',
                f'The {name} channel is off or not configured',
            )
        wanted = str(chat_id or '').strip()
        # A Slack DM channel id (D...) is not what the allow-list holds (user ids), so where the
        # channel trusts turn ids any id the turn produced is accepted. There is no fallback to
        # the first allowed id: that may be somebody else, so the report stays in the bell.
        trusted = self.trust_turn_ids or (wanted and wanted in self.allowed())
        target = wanted if trusted else ''
        if target:
            return await sender.send_text(target, text)
        return False, localefmt.chu(
            f'Chưa có {self.idl()} nào được phép', f'No allowed {self.idl()} yet'
        )

    async def test(self) -> dict:
        people = self.allowed()
        sender = self._one_shot_transport()
        if not (sender and people):
            who = self.idl()
            problem = localefmt.chu(
                f'Bật kênh, điền đủ thông tin và cho phép ít nhất một {who} trước đã.',
                f'Turn the channel on, fill in the credentials and allow at least one {who} first.',
            )
            return {'ok': False, 'error': problem}
        hello = localefmt.chu(
            f'Naota đã kết nối qua {self.label}. Nhắn câu hỏi bất kỳ nhé.',
            f'Naota is connected through {self.label}. Ask anything.',
        )
        outcomes = [(person, *await sender.send_text(person, hello)) for person in people]
        delivered = sum(1 for _person, ok, _err in outcomes if ok)
        failures = [f'{person}: {str(err)[:120]}' for person, ok, err in outcomes if not ok]
        return dict(
            ok=delivered > 0, sent=delivered, total=len(people), error='; '.join(failures)[:400]
        )

    def missing(self) -> str:
        """What stops this channel from carrying background results; "" when nothing does."""
        section = self.cfg()
        name = self.label
        gap = None
        if not section.get('enabled'):
            gap = (f'{name} chưa bật', f'{name} is not enabled')
        elif not self.configured(section):
            gap = (f'{name} thiếu thông tin đăng nhập', f'{name} is missing credentials')
        elif not self.allowed(section):
            who = self.idl()
            gap = (f'{name} chưa có {who} được phép', f'{name} has no allowed {who}')
        return localefmt.chu(*gap) if gap else ''


def _lazy_class(module_name: str, class_name: str) -> Callable:
    """A loader for a transport class, imported only when the channel actually starts, so a
    platform library that is not installed never breaks the import of this module."""

    def load():
        return getattr(importlib.import_module(module_name), class_name)

    return load


def _only_digits(v) -> str:
    """Only the digits (a phone number id typed with spaces or dashes)."""
    return ''.join(char for char in str(v or '') if char.isdecimal())


def _trimmed(v) -> str:
    return str(v or '').strip()


def lark_domain(v) -> str:
    """ "lark" (international, open.larksuite.com) unless the owner chose "feishu" (China). Lark
    is the default because businesses outside mainland China sign up for it."""
    return 'feishu' if _trimmed(v).lower() == 'feishu' else 'lark'


def _slack_credentials(c):
    return f'{c.get("bot_token", "")} {c.get("app_token", "")}'


def _whatsapp_credentials(c):
    return dict(
        phone_number_id=c.get('phone_number_id', ''),
        access_token=c.get('access_token', ''),
        app_secret=c.get('app_secret', ''),
    )


def _discord_credentials(c):
    return str(c.get('bot_token', '') or '')


def _lark_credentials(c):
    return dict(
        app_id=_trimmed(c.get('app_id', '')),
        app_secret=c.get('app_secret', ''),
        domain=lark_domain(c.get('domain')),
    )


SLACK = OwnerChannel(
    key='slack',
    label='Slack',
    prefix='slack:',
    transport=_lazy_class('slack_bot', 'SlackBot'),
    credentials=_slack_credentials,
    required=('bot_token', 'app_token'),
    id_label=('Slack user ID', 'Slack user ID'),
    secret_fields=('bot_token', 'app_token'),
    trust_turn_ids=True,
)

WHATSAPP = OwnerChannel(
    key='whatsapp',
    label='WhatsApp',
    prefix='whatsapp:',
    transport=_lazy_class('whatsapp_bot', 'WhatsAppBot'),
    credentials=_whatsapp_credentials,
    required=('phone_number_id', 'access_token', 'app_secret'),
    id_label=('số điện thoại', 'phone number'),
    plain={'phone_number_id': _only_digits},
    secret_fields=('access_token', 'app_secret'),
)

DISCORD = OwnerChannel(
    key='discord',
    label='Discord',
    prefix='discord:',
    transport=_lazy_class('discord_bot', 'DiscordBot'),
    credentials=_discord_credentials,
    required=('bot_token',),
    id_label=('Discord user ID', 'Discord user ID'),
    secret_fields=('bot_token',),
    trust_turn_ids=True,
)

LARK = OwnerChannel(
    key='lark',
    label='Lark',
    prefix='lark:',
    transport=_lazy_class('lark_bot', 'LarkBot'),
    credentials=_lark_credentials,
    required=('app_id', 'app_secret'),
    id_label=('Lark open_id', 'Lark open_id'),
    plain={'app_id': _trimmed, 'domain': lark_domain},
    secret_fields=('app_secret',),
    trust_turn_ids=True,
)

ALL = (SLACK, WHATSAPP, DISCORD, LARK)


def get(key: str):
    """The channel stored under the settings section `key`; None when there is none."""
    return next((channel for channel in ALL if channel.key == key), None)


def by_prefix(owner_chat: str):
    """(channel, raw id) for an owner_chat such as "slack:D123", or (None, "")."""
    text = str(owner_chat or '')
    match = next((channel for channel in ALL if text.startswith(channel.prefix)), None)
    return (match, text.removeprefix(match.prefix)) if match else (None, '')


def whatsapp_app_secrets(account_secrets=()) -> list:
    """Every app secret a genuine WhatsApp webhook may be signed with: the control number's,
    then each customer-bot account's."""
    own = _trimmed(WHATSAPP.cfg().get('app_secret'))
    return ([own] if own else []) + [secret for secret in account_secrets if secret]
