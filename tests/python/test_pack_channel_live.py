"""A channel from a Store pack works the moment it is installed, with Naota still running.

    python tests/run.py pack_channel_live

Offline. The bug this guards against: the inbox (`conversations.KENH`) and the bot store
(`chatbot_store.KENH`) used to copy the channel registry once, at import time. A pack channel
added or enabled after that was invisible to both until a restart: the inbox dropped each of
its messages (`ghi_su_kien` said "unknown channel" and the bot runtime hid the error), and a
bot made on it was stored as a Telegram bot. It surfaced while the Pancake and Zernio inbox
channels of naota-store were being built.

The order matters, so main is imported before the pack exists. After that:
1. the import-time copies really miss the channel, so what follows goes through the live path;
2. the inbox stores a customer message on the channel and labels it;
3. the bot store keeps the channel on a new bot and names it in its replies;
4. once the pack is disabled, the inbox refuses the channel like any unknown one.
"""

from _paths import ROOT, SERVER  # noqa: F401
import json
import os
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-pack-chan-live-')
os.environ['NAOTA_STATE_DIR'] = STATE

import main  # noqa: E402,F401
import packs  # noqa: E402
import channels  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
from plugins_host import _digest_thu_muc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:400] + ']'
    print(line)
    if not passed:
        failures.append(label)


CHANNEL_ID = 'livedemo'
PACK_ID = 'live-demo-pack'

CHANNEL_MODULE = """
from channels import KenhSpec
SPEC = KenhSpec(id="livedemo", nhan="Live Demo", kind="bot", nang_luc={"gui_chu": True})

class Transport:
    pass
"""

MANIFEST = '\n'.join(
    [
        'format: naota-pack',
        'spec: 1',
        f'id: {PACK_ID}',
        'version: 1.0.0',
        'name: {vi: D, en: D}',
        'description: {vi: D}',
        'compat: {app: ">=0.1.0"}',
        'provides:',
        '  channels: [channels/livedemo.py]',
        '',
    ]
)


def install_pack():
    folder = Path(STATE) / 'packs' / PACK_ID
    (folder / 'channels').mkdir(parents=True)
    (folder / 'naota-pack.yaml').write_text(MANIFEST, encoding='utf-8')
    (folder / 'channels' / 'livedemo.py').write_text(CHANNEL_MODULE, encoding='utf-8')
    return folder


def set_pack_enabled(folder, enabled):
    entry = {'enabled': enabled, 'code_digest': _digest_thu_muc(folder)}
    packs.LEDGER.write_text(json.dumps({PACK_ID: entry}))
    packs.invalidate()


def customer_message(**fields):
    event = {'channel': CHANNEL_ID, 'account_id': 'acc-1', 'sender_type': 'customer'}
    event.update(fields)
    return conversations.ghi_su_kien(event)


check(
    '0. before install the registry has no live demo channel',
    channels.spec(CHANNEL_ID) is None,
    channels.ids(),
)

pack_folder = install_pack()
set_pack_enabled(pack_folder, True)

# Step 1: the registry is live, the module-level copies are not.
check(
    '1. the channel registry picks up the pack channel with no restart',
    channels.spec(CHANNEL_ID) is not None,
    channels.ids(),
)
check(
    '1. the copies taken at import time still lack it',
    CHANNEL_ID not in conversations.KENH and CHANNEL_ID not in chatbot_store.KENH,
)

# Step 2: the inbox side.
stored = customer_message(
    account_name='Shop',
    external_chat_id='chat-1',
    chat_type='private',
    chat_title='Chị Hoa',
    sender_id='cus-1',
    sender_name='Chị Hoa',
    message_type='text',
    text='Còn hàng không shop?',
    network='shopee',
)
check(
    '2. a message on the pack channel lands in the inbox',
    stored.get('ok') and stored.get('conversation_id'),
    stored,
)
# There is no per-chat `network` column in Naota yet (f2baadb3 brings it); only the label is read.
live_label = conversations.channel_label(CHANNEL_ID)
check('2. the inbox reads the channel label live', live_label == 'Live Demo', live_label)

# Step 3: the bot side.
cleaned = chatbot_store._clean_kenh(CHANNEL_ID)
check('3. the bot store accepts the pack channel as is', cleaned == CHANNEL_ID, cleaned)
check(
    '3. a channel nobody knows still maps to the default',
    chatbot_store._clean_kenh('nope') == chatbot_store.KENH_DEFAULT,
)
bot_id, create_error = chatbot_store.create_bot(
    {'name': 'Bot Live', 'agent_slug': 'ban-hang', 'brain': 'brain', 'channel': CHANNEL_ID}
)
saved_bot = chatbot_store.get_bot(bot_id) or {}
check(
    '3. the new bot is stored on the pack channel',
    bot_id and saved_bot.get('channel') == CHANNEL_ID,
    (bot_id, create_error),
)
enabled, reason = chatbot_store.set_enabled(bot_id, True)
check(
    '3. enabling it with no token fails and the reason names the channel',
    not enabled and 'Live Demo' in str(reason),
    reason,
)

# Step 4: disabling the pack takes the channel away again.
set_pack_enabled(pack_folder, False)
refused = customer_message(external_chat_id='chat-2', text='hi')
check('4. with the pack disabled the inbox refuses the channel', not refused.get('ok'), refused)

print()
print('FAILED: ' + ', '.join(failures) if failures else 'all ok')
raise SystemExit(1 if failures else 0)
