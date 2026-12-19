"""/notes on Telegram: the command sits in the bot menu, and a photo whose caption is a command
is routed to that command.

Runs by hand or in CI, no pytest and no network:

    python tests/run.py telegram_notes

What is pinned: BOT_COMMANDS lists 'notes' and every command name is valid (a-z0-9_);
_caption_command_text moves a command caption to the front and keeps the path marker, leaves a
plain or empty caption alone, and returns nothing when the attachment yielded nothing; and the
command branch parses that text into cmd 'notes' with an argument that still holds the path.
"""

from _paths import SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import re
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tgnotes-'))

import telegram_bot as tb  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


# Telegram only accepts a-z, 0-9 and underscore in menu command names.
VALID_COMMAND_NAME = re.compile(r'^[a-z0-9_]+$')

# The one-line marker _ingest_attachment writes; the caption is appended after it.
PHOTO_MARKER = '[Người dùng gửi ảnh qua Telegram, gateway đã tải về: /inbox/telegram/photo_9.jpg]'
PHOTO_PATH = '/inbox/telegram/photo_9.jpg'
NOTE_TEXT = 'mua sữa cho khách'
PLAIN_CAPTION = 'ảnh sản phẩm nước mắm'


def parse_like_dispatch(text):
    """Split a message the way _dispatch does: first word is the command, the rest its argument."""
    words = text.split(maxsplit=1)
    command = words[0][1:].lower()
    argument = words[1].strip() if len(words) > 1 else ''
    return command, argument


# The bot menu
menu_names = [entry['command'] for entry in tb.BOT_COMMANDS]
check("the menu holds 'notes'", 'notes' in menu_names)
check(
    'the notes entry mentions Sources in its description',
    any(e['command'] == 'notes' and 'source' in e['description'].lower() for e in tb.BOT_COMMANDS),
)
check('every command name is a-z0-9_', all(VALID_COMMAND_NAME.match(n) for n in menu_names))
check('no command name appears twice', len(menu_names) == len(set(menu_names)))

# A command caption with note text: the command comes first, the path marker follows.
with_note = tb._caption_command_text(PHOTO_MARKER + '\n/notes ' + NOTE_TEXT, '/notes ' + NOTE_TEXT)
check("a '/notes ...' caption puts the command first", with_note.startswith('/notes '))
check("a '/notes ...' caption keeps the path marker", PHOTO_MARKER in with_note)

command, argument = parse_like_dispatch(with_note)
check("the parsed command is 'notes'", command == 'notes')
check('the argument keeps the note text', NOTE_TEXT in argument)
check('the argument keeps the photo path', PHOTO_PATH in argument)

# A bare '/notes' caption (just capturing the photo) is still a command; the marker is its argument.
bare = tb._caption_command_text(PHOTO_MARKER + '\n/notes', '/notes')
check("a bare '/notes' caption is still a command", bare.startswith('/notes'))
check("a bare '/notes' caption carries the path", PHOTO_MARKER in bare)

# A plain caption is not a command, so the ingested text stays exactly as before.
plain_ingested = PHOTO_MARKER + '\n' + PLAIN_CAPTION
check(
    'a plain caption leaves the ingested text unchanged',
    tb._caption_command_text(plain_ingested, PLAIN_CAPTION) == plain_ingested,
)
check(
    "a plain caption does NOT start with '/'",
    not tb._caption_command_text(plain_ingested, PLAIN_CAPTION).startswith('/'),
)

# No caption at all keeps the marker as it is.
check(
    'an empty caption keeps the marker', tb._caption_command_text(PHOTO_MARKER, '') == PHOTO_MARKER
)
check(
    'a None caption keeps the marker', tb._caption_command_text(PHOTO_MARKER, None) == PHOTO_MARKER
)

# Nothing was downloaded, so even a command caption has no file to talk about.
check('empty ingested text gives an empty result', tb._caption_command_text('', '/notes x') == '')

print()
if failures:
    print('FAILED (%d): %s' % (len(failures), ', '.join(failures)))
    sys.exit(1)
print('ALL PASS')
