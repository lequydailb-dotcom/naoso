"""customer_avatar.py: a bot looks at a customer's profile picture once, to address them right.

A Vietnamese bot has to choose anh, chị, em, cô or chú, and a Zalo or Facebook display name
rarely shows gender or age, so bots kept calling women "anh". The only fix used to be a staff
member writing "Chị" into the customer's note.

How it works, step by step:
- A channel whose own lookup already returns the picture link (Zalo OA `user/detail`, the
  Messenger and Instagram User Profile API) passes it with the message as `meta["user_avatar"]`,
  and it is stored on the customer (`customers.avatar_url`). A chat with no link yet asks the
  platform once through the inbox's "View profile" action (`conversation_actions.profile`);
  that is how a personal Zalo chat gets one.
- The first time a bot answers that customer, a brain that can see images (borrowed_eyes order:
  the owner's main brain, the ChatGPT plan, Claude Code) looks at the picture ONCE and answers
  one line from a fixed vocabulary: gender, age group, form of address. Only those words are
  kept, never the model's free text, together with a hash of the picture's bytes.
- A new link is downloaded (the file is named after the customer and the link, never shared
  between customers) and compared by those bytes. Facebook signs the same picture with a new
  link on every lookup and all its links share one path
  (`platform-lookaside.fbsbx.com/platform/profilepic/?psid=...`), so a link alone never stands
  for the picture. The same picture is never looked at twice; a changed one is, once a channel
  passes its new link (personal Zalo never does, so it is asked again after REFRESH_S). One
  saved picture is kept per customer, and nothing is downloaded while no connected brain can
  look.
- The bot's prompt receives the guess as data that may be wrong, ranked below what the customer
  says about themselves, the customer profile and the owner's rules. A picture that is not one
  person's face (logo, landscape, group, cartoon) yields nothing, and the bot keeps a neutral
  "anh/chị".
- The first turn waits at most WAIT_S for the look; after that it answers without one and the
  look finishes in the background for the next turn. A failed look is retried after RETRY_S,
  not on every message.

Operator switch: NAOTA_AVATAR_HINT=0 turns this off. Each look is one small image call on a
brain the owner connected.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
import time
import unicodedata
from collections.abc import Awaitable, Callable
from pathlib import Path

import conversations

_HOUR = 3600
WAIT_S = 12.0  # longest wait a customer's first reply accepts for the look
LOOK_TIMEOUT_S = 30.0  # for one brain to look at one small picture
PROFILE_TIMEOUT_S = 45.0  # asking the platform for the link (personal Zalo goes through the CLI)
FETCH_TIMEOUT_S = 30.0  # downloading the picture itself
RETRY_S = 6 * _HOUR  # a failed look (no eyes connected, expired link) waits this long
PROFILE_RETRY_S = 24 * _HOUR  # a platform that gave no link is not asked again before this
REFRESH_S = 30 * 24 * _HOUR  # a link no channel passes on (personal Zalo) is asked for again

# The only words ever kept from the model's answer; Vietnamese answers are understood too.
# Nothing else the model says reaches the bot.
GENDERS = {
    **dict.fromkeys(('female', 'woman', 'nữ'), 'female'),
    **dict.fromkeys(('male', 'man', 'nam'), 'male'),
}
_AGE_GROUPS = ('child', 'young adult', 'middle-aged', 'elderly')
AGES = {
    **{group: group for group in _AGE_GROUPS},
    **dict(zip(('trẻ em', 'thanh niên', 'trung niên', 'lớn tuổi'), _AGE_GROUPS)),
}
CALLS = tuple('chị anh em cô chú bác bạn anh/chị'.split())

INSTRUCTIONS = ' '.join(
    (
        'You look at the profile picture of a customer chatting with a shop, so the shop can '
        'address them politely.',
        'Only state what is clearly visible; do not guess when unsure.',
        'Answer with exactly ONE line in the requested format, with no explanation and nothing '
        'else.',
    )
)
PROMPT_ASK = '\n'.join(
    (
        "This is the customer's profile picture. Answer with exactly one line in the format "
        '`gender; age group; form of address`, where:',
        '- gender: female, male, or unknown',
        '- age group: child, young adult, middle-aged, elderly, or unknown',
        '- form of address (what a Vietnamese shop calls this customer): '
        'chị, anh, em, cô, chú, bác, bạn, or anh/chị',
        'If the picture is not a clear portrait of ONE person (a logo, text, a landscape, an '
        'object, an animal, a cartoon, several people, a blurry photo), answer '
        '`unknown; unknown; anh/chị`.',
        'Example: `female; middle-aged; chị`',
    )
)

# Starts on a new line so it sits apart from the rest of the bot's prompt.
_PROMPT_BLOCK = '\n' + ' '.join(
    (
        "CUSTOMER'S PROFILE PICTURE: a model looked at the profile picture of the person writing "
        'and guessed: {hint}.',
        'This is only a guess from a picture and CAN BE WRONG (it may show a relative, an old '
        'photo, a picture from the internet).',
        'Use it only to choose how to address the customer when nothing surer is known; what the '
        "customer says about themselves, the customer profile and the owner's instructions "
        'always come first.',
        "Never mention the profile picture, or the customer's gender or age, to the customer.",
    )
)

# (picture path) -> {"ok", "text", "who"} or {"ok": False, "errors"}
LookFn = Callable[[str], Awaitable[dict]]
# (conversation-like row) -> {"picture": url, ...}
ProfileFn = Callable[[dict], Awaitable[dict]]

_LOOK: LookFn | None = None
_PROFILE: ProfileFn | None = None
_CAN_LOOK: Callable[[], bool] | None = None
# customer id -> the look running for that customer, so two messages share one look
_INFLIGHT: dict[int, asyncio.Future] = {}

_LOG = '[customer avatar]'


def wire(
    look: LookFn | None = None,
    profile: ProfileFn | None = None,
    can_look: Callable[[], bool] | None = None,
) -> None:
    """Called by main.py with the eyes (borrowed_eyes with this module's question), the platform
    profile lookup, and a check of whether any connected brain can look at a picture right now
    (when none can, nothing is downloaded)."""
    global _LOOK, _PROFILE, _CAN_LOOK
    _LOOK = look
    _PROFILE = profile
    _CAN_LOOK = can_look


def enabled() -> bool:
    """On unless the operator sets NAOTA_AVATAR_HINT=0 (each new picture costs one image call)."""
    setting = os.environ.get('NAOTA_AVATAR_HINT', '1').strip().lower()
    return setting not in {'0', 'false', 'off', 'no'}


def picture_file_stem(customer_id: int, url: str | None) -> str:
    """File name of a saved picture: one customer plus one exact link.

    `image_vision.fetch_image` reuses a file that already has the name, so a name made from the
    link alone could hand one customer another's picture (Messenger links differ only in the
    query string).
    """
    link_hash = hashlib.sha1(str(url or '').encode('utf-8')).hexdigest()
    return f'c{int(customer_id)}-{link_hash[:16]}'


def _clean_word(raw: str) -> str:
    text = unicodedata.normalize('NFC', str(raw or '')).strip()
    text = text.strip('`\'".').lower()
    return ' '.join(text.split())


def _default_call(gender: str) -> str:
    return 'chị' if gender == 'female' else 'anh'


def parse(text: str | None) -> dict[str, str]:
    """The model's line as `{gender, age, call}` from the fixed vocabulary.

    A field is "" where the model said "unknown" or anything outside the vocabulary. Only these
    words are kept, so nothing a model (or writing inside a picture) says reaches the bot.
    """
    first_line = ''
    for candidate in str(text or '').splitlines():
        if candidate.strip():
            first_line = candidate
            break
    fields = [_clean_word(piece) for piece in re.split(r'[;|]', first_line)]
    fields += [''] * (3 - len(fields))
    gender = GENDERS.get(fields[0], '')
    if not gender:
        return {'gender': '', 'age': '', 'call': ''}
    call = fields[2] if fields[2] in CALLS else _default_call(gender)
    return {'gender': gender, 'age': AGES.get(fields[1], ''), 'call': call}


_PERSON = {'female': 'a woman', 'male': 'a man'}


def hint_text(look: object) -> str:
    """What the bot reads about the picture; "" when the picture told nothing."""
    known = look if isinstance(look, dict) else {}
    gender = str(known.get('gender') or '')
    person = _PERSON.get(gender)
    if person is None:
        return ''
    if known.get('age') in AGES.values():
        person = f'{person}, {known["age"]}'
    address = known.get('call')
    if address not in CALLS:
        address = _default_call(gender)
    return f'looks like {person}; in Vietnamese call them "{address}"'


def prompt_block(hint: str) -> str:
    if not hint:
        return ''
    return _PROMPT_BLOCK.format(hint=hint)


def _write_look(customer_id: int, look: dict, url: str | None) -> None:
    try:
        conversations.set_customer_avatar(customer_id, look=look, url=url)
    except Exception as error:  # noqa: BLE001 - a failed write only means looking again later
        print(f'{_LOG} not saved: {type(error).__name__}: {error}', file=sys.stderr)


async def _persist(customer_id: int, look: dict, url: str | None = None) -> None:
    """Store on a worker thread: the event loop serves every chat (test_loop_blocking_budget)."""
    await asyncio.to_thread(_write_look, customer_id, dict(look), url)


def _picture_hash(path) -> str:
    content = Path(path).read_bytes()
    return hashlib.sha1(content).hexdigest()


async def _platform_link(row: dict) -> str:
    """The link the platform gives right now (the inbox's "View profile"), "" when it gives none."""
    answer = {}
    try:
        if _PROFILE:
            answer = await asyncio.wait_for(_PROFILE(row), PROFILE_TIMEOUT_S)
    except Exception as error:  # noqa: BLE001
        answer = {'note': f'{type(error).__name__}: {error}'}
    return conversations.avatar_url((answer or {}).get('picture'))


def _drop_older_pictures(folder: Path, customer_id: int, keep: Path) -> None:
    """One saved picture per customer: a re-signed link downloads a copy, a new picture leaves an
    older one behind."""
    try:
        for leftover in Path(folder).glob(f'c{int(customer_id)}-*'):
            if leftover.is_file() and leftover.resolve() != Path(keep).resolve():
                leftover.unlink()
    except OSError as error:
        print(f'{_LOG} old picture not removed: {type(error).__name__}', file=sys.stderr)


def _mark_confirmed(look: dict, url: str, handed: str, now: float) -> None:
    """Record a picture confirmed at `url`: looked at, or the same bytes as the one looked at.

    Called only after success. A link marked as replaced is matched on later messages without any
    retry, so marking it before a failed look would leave that customer never looked at again.
    """
    for stale_key in ('tried', 'retry_at', 'why', 'replaced'):
        look.pop(stale_key, None)
    look['src'] = url
    look['checked_at'] = now
    if handed and url != handed:
        # Some channels keep passing the link they read once (Messenger, until a restart).
        # Remember it was replaced, or every message would fetch the dead link and ask again.
        look.update(replaced=handed)


class _Look:
    """One attempt to see a customer's picture; `url` follows every link tried, for the record."""

    def __init__(self, row: dict, url: str, root: Path):
        self.row = row
        self.customer = int(row['customer_id'])
        self.look = dict(row.get('look') or {})
        self.now = time.time()
        self.root = root
        # The link this turn started from: what hint_for_turn compares on the next message.
        self.handed = url
        self.url = url
        self.asked = False

    async def save(self, with_url: bool = False) -> None:
        await _persist(self.customer, self.look, url=self.url if with_url else None)

    async def fetch(self, image_vision, dest: Path):
        stem = picture_file_stem(self.customer, self.url)
        download = image_vision.fetch_image(self.url, dest, stem)
        return await asyncio.wait_for(download, FETCH_TIMEOUT_S)

    async def download(self):
        """(saved file, folder) of the picture; asks the platform for a newer link once."""
        import image_vision

        attachments = await asyncio.to_thread(image_vision.image_gen._attachments_dir, self.root)
        channel_folder = re.sub(r'[^a-z0-9_]', '_', str(self.row['channel']))
        dest = attachments / 'avatars' / channel_folder
        saved, why = await self.fetch(image_vision, dest)
        if not saved and not self.asked and _PROFILE is not None:
            # A link kept for days may have expired (Facebook signs links for a limited time).
            newer = await _platform_link(self.row)
            if newer and newer != self.url:
                self.url = newer
                await self.save(with_url=True)
                saved, why = await self.fetch(image_vision, dest)
        if saved:
            return saved, dest
        problem = why or 'the picture could not be fetched'
        raise RuntimeError(problem)

    async def see(self, saved, digest: str) -> None:
        eyes = _LOOK
        if eyes is None:
            raise RuntimeError('no eyes wired')
        reply = await eyes(str(saved))
        if not (reply or {}).get('ok'):
            reasons = (reply or {}).get('errors') or ['no brain could look at the picture']
            raise RuntimeError('; '.join(reasons))
        guess = parse(reply.get('text') or '')
        self.look.update(sha=digest, who=str(reply.get('who') or ''), at=self.now, **guess)

    async def run(self) -> str:
        if not self.url:
            self.asked = True
            self.url = await _platform_link(self.row)
            if not self.url:
                self.look['profile_retry_at'] = self.now + PROFILE_RETRY_S
                await self.save()
                return hint_text(self.look)
            await self.save(with_url=True)
        saved, dest = await self.download()
        digest = await asyncio.to_thread(_picture_hash, saved)
        await asyncio.to_thread(_drop_older_pictures, dest, self.customer, saved)
        # The same bytes behind a new link (a re-signed Facebook link) need no second look.
        seen_before = self.look.get('sha') == digest
        if not seen_before:
            await self.see(saved, digest)
        _mark_confirmed(self.look, self.url, self.handed, self.now)
        await self.save()
        if not seen_before:
            # Only who looked goes to the log, never the guess: logs end up in public issues.
            who = self.look['who']
            print(
                f'{_LOG} {self.row["channel"]} customer {self.customer}: looked at by {who}',
                file=sys.stderr,
            )
        return hint_text(self.look)

    async def failed(self, error: Exception) -> str:
        # The link the turn started from and the one tried last both wait out RETRY_S,
        # whichever of them the next message brings.
        tried_links = [link for link in dict.fromkeys((self.handed, self.url)) if link]
        self.look.update(
            tried=tried_links,
            retry_at=self.now + RETRY_S,
            why=f'{type(error).__name__}: {error}'[:200],
        )
        await self.save()
        place = f'{self.row.get("channel")} customer {self.customer}'
        print(f'{_LOG} {place}: {self.look["why"]}', file=sys.stderr)
        return hint_text(self.look)


async def _see_and_record(row: dict, url: str, root: Path) -> str:
    """Get a link if needed, download the picture, have it looked at unless those bytes were seen
    already, and store the result. Returns the hint and never raises."""
    attempt = _Look(row, url, root)
    try:
        return await attempt.run()
    except Exception as error:  # noqa: BLE001 - an unseen picture must never cost the reply
        return await attempt.failed(error)


def _tried_links(look: dict) -> list:
    recorded = look.get('tried')
    if isinstance(recorded, list):
        return recorded
    return [recorded] if recorded else []


def _link_to_look(look: dict, given: str, url: str, now: float):
    """The link to look at this turn ('' asks the platform for one), or None to skip the look."""
    can_ask = _PROFILE is not None
    last_checked = float(look.get('checked_at') or look.get('at') or 0)
    retry_pending = float(look.get('retry_at') or 0) > now
    profile_waiting = float(look.get('profile_retry_at') or 0) > now
    # A channel that never passes a link (personal Zalo) would keep the first picture forever:
    # ask again now and then, but never while a failed try is still waiting out RETRY_S.
    refresh_due = bool(
        not given
        and url
        and last_checked
        and now - last_checked > REFRESH_S
        and can_ask
        and not retry_pending
        and not profile_waiting
    )
    if refresh_due:
        return ''
    if url and url in (look.get('src'), look.get('replaced')):
        return None
    if not url and (not can_ask or profile_waiting):
        return None
    if url and retry_pending and url in _tried_links(look):
        return None
    return url or ''


def _shared_look(customer_id: int, row: dict, url: str, root) -> asyncio.Future:
    """The look already running for this customer, or a new one."""
    running = _INFLIGHT.get(customer_id)
    if running is not None and not running.done():
        return running
    task = asyncio.get_running_loop().create_task(_see_and_record(row, url, Path(root)))
    _INFLIGHT[customer_id] = task

    def forget(finished, owner=customer_id):
        if _INFLIGHT.get(owner) is finished:
            _INFLIGHT.pop(owner, None)

    task.add_done_callback(forget)
    return task


async def _eyes_available() -> bool:
    """Whether some connected brain can look at a picture right now; True if that is unknown."""
    checker = _CAN_LOOK
    if checker is None:
        return True
    try:
        return bool(await asyncio.to_thread(checker))
    except Exception:  # noqa: BLE001 - an unreadable setting only means trying the look
        return True


async def hint_for_turn(
    channel: str, account_id: str, chat_id: str, given_url: str, root: str | Path
) -> str:
    """The guess about the person in this PRIVATE chat for the bot's prompt, or "".

    "" when switched off, for a group or comment thread, with no picture, when the picture tells
    nothing, or while a look still runs past WAIT_S. Never raises.
    """
    if not chat_id or _LOOK is None or not enabled():
        return ''
    try:
        record = await asyncio.to_thread(
            conversations.customer_avatar, channel, account_id, str(chat_id)
        )
    except Exception as error:  # noqa: BLE001
        print(f'{_LOG} read failed: {type(error).__name__}: {error}', file=sys.stderr)
        return ''
    if not record:
        return ''
    known_look = record['look']
    handed_now = conversations.avatar_url(given_url)
    url = _link_to_look(known_look, handed_now, handed_now or record['url'], time.time())
    # No brain can look right now: nothing is downloaded.
    if url is None or not await _eyes_available():
        return hint_text(known_look)
    task = _shared_look(int(record['customer_id']), record, url, root)
    pending = asyncio.shield(task)
    try:
        return await asyncio.wait_for(pending, WAIT_S)
    except Exception:  # noqa: BLE001 - past WAIT_S the look goes on for the next turn
        return hint_text(known_look)
