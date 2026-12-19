"""The tool trail under owner replies is governed by a single setting, on every chat channel.

    python tests/run.py tool_trace_switch      (no network)

What is covered:
  1. bot_gateway.with_trace appends the trail only while the switch is on, and a source that
     raises (or no source at all) counts as off;
  2. main.py feeds the switch from settings.chat.tool_trace, off unless explicitly true, and the
     settings route stores it;
  3. each owner channel that used to draw its own trail now asks the switch, and Telegram and
     Slack skip the status message while it is off;
  4. the Channels page draws and saves the checkbox, and both dictionaries carry its words.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_gateway  # noqa: E402

failed_labels = []


def expect(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  [{detail}]'
    print(line)
    if not passed:
        failed_labels.append(label)


def server_source(module):
    return (SERVER / f'{module}.py').read_text(encoding='utf-8')


def raising_source():
    raise RuntimeError('settings unreadable')


# Part 1: with_trace and trace_wanted under each kind of source.
bot_gateway.set_trace_source(lambda: True)
with_trail = bot_gateway.with_trace('Xong rồi', ['naota_search_tools'], 31)
expect(
    'on: the trail goes under the answer',
    with_trail.startswith('Xong rồi\n\n⚙ ') and with_trail.endswith('31s'),
    with_trail,
)
only_trail = bot_gateway.with_trace('', [], 2)
expect('on, empty answer: the trail alone', only_trail == '✓ Trả lời trực tiếp · 2s')

bot_gateway.set_trace_source(lambda: False)
expect('off: the answer alone', bot_gateway.with_trace('Xong rồi', ['x'], 31) == 'Xong rồi')
expect('off: trace_wanted says so', bot_gateway.trace_wanted() is False)

bot_gateway.set_trace_source(raising_source)
expect('a broken source keeps the default: no trail', bot_gateway.trace_wanted() is False)
bot_gateway.set_trace_source(None)
expect('no source: off', bot_gateway.trace_wanted() is False)

# Part 2: main.py connects the setting to the gateway.
main_py = server_source('main')
expect('main.py wires the switch', 'bot_gateway.set_trace_source(tool_trace_on)' in main_py)
expect(
    'default off, only an explicit true turns it on',
    '(current.get("chat") or {}).get("tool_trace", False) is True' in main_py,
)
expect(
    'the settings route saves it',
    'for switch in ("suggest_next", "plan_tool", "tool_trace", "auto_project"):' in main_py,
)

# Part 3: the channels. These six build the trail text through with_trace, and none may keep
# the old private helper.
TRAIL_CHANNELS = (
    'messenger_bot',
    'wechat_bot',
    'whatsapp_bot',
    'threads_bot',
    'zalo_oa_bot',
    'zalo_bot',
)
for module in TRAIL_CHANNELS:
    code = server_source(module)
    uses_gateway = 'with_trace(reply, tools' in code
    expect(f'{module}: the trail goes through with_trace', uses_gateway and 'dong_vet(' not in code)
# These two only decide whether to show a trail, so they must ask the switch.
for module in ('discord_bot', 'lark_bot'):
    asks_switch = 'not self.giau_trang_thai and trace_wanted()' in server_source(module)
    expect(f'{module}: the trail asks the switch', asks_switch)
expect(
    'telegram: no status message when off',
    'quiet_status = self.giau_trang_thai or not trace_wanted()' in server_source('telegram_bot'),
)
expect(
    'slack: no status message when off',
    'show_status = not self.giau_trang_thai and trace_wanted()' in server_source('slack_bot'),
)

# Part 4: the dashboard checkbox and its translations.
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
expect(
    'Channels page: the switch is drawn and saved',
    'id="achTrace"' in console_js
    and "saveSetting('chat', { tool_trace: box.checked })" in console_js,
)
expect(
    'Channels page: the box is ticked only when the owner turned the trail on',
    "id=\"achTrace\"${(s.chat || {}).tool_trace === true ? ' checked' : ''}>" in console_js,
)
SWITCH_KEYS = ('ach.tool_trace', 'ach.tool_trace_h', 'ach.tool_trace_saved', 'ach.tool_trace_fail')
for lang in ('vi', 'en'):
    words = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    expect(f"i18n {lang}: the switch's words exist", all(words.get(key) for key in SWITCH_KEYS))

expect('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failed_labels:
    print(f'\n{len(failed_labels)} FAIL')
    sys.exit(1)
print('\nPASS')
