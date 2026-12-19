"""What you pick in Settings is the voice you actually hear.

    python tests/run.py giong_nam_nu      (offline, Edge is never contacted)

The bug: Settings said female, a male voice spoke, and saving again changed nothing. The Edge voice
was only stored in the localStorage of one browser, so a voice chosen on the laptop never reached
the phone, nor the voice notes Naota records for Telegram and Zalo. This file checks that:
  1. POST /settings stores `edge_voice` (an Edge voice name or "auto") and rejects anything else,
     and /voice/options hands it back;
  2. voice notes use that voice when it can read the text, otherwise the default for the language;
  3. each live voice the server offers is tagged male or female in dashboard/voice-catalog.js (alloy
     alone is neutral), so the Settings list never shows a bare name again.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import re
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gioi-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from fastapi.testclient import TestClient  # noqa: E402
import config as c  # noqa: E402
import main  # noqa: E402
import voice_live  # noqa: E402
import voice_note  # noqa: E402

failures = []


def check(name, cond, detail=''):
    tail = f'  [{detail}]' if detail and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{tail}")
    if not cond:
        failures.append(name)


client = TestClient(main.app, base_url='http://127.0.0.1:7777')


def save_voice(data):
    return client.post('/settings', data={'section': 'voice', 'data': json.dumps(data)})


def stored_voice():
    return (c.read_settings().get('voice') or {}).get('edge_voice')


def read_repo(rel):
    return (ROOT / rel).read_text(encoding='utf-8')


# === 1. The server keeps edge_voice ===
resp = save_voice({'tts_provider': 'edge', 'edge_voice': 'vi-VN-HoaiMyNeural'})
check('saving an Edge voice replies ok', resp.status_code == 200 and resp.json().get('ok') is True)
check('settings now hold that Edge voice', stored_voice() == 'vi-VN-HoaiMyNeural')
save_voice({'edge_voice': '<script>'})
check('something that is no Edge voice gets rejected', stored_voice() == 'vi-VN-HoaiMyNeural')
save_voice({'edge_voice': 'auto'})
check("'auto', meaning follow the language, is allowed", stored_voice() == 'auto')
AVA = 'en-US-AvaMultilingualNeural'
save_voice({'edge_voice': AVA})
options = client.get('/voice/options?brains=0').json()
check(
    'the Settings card gets the saved Edge voice from /voice/options',
    (options.get('tts') or {}).get('edge_voice') == AVA,
)
check(
    'GET /settings includes it as well, which the dashboard uses to sync this browser',
    (client.get('/settings').json().get('voice') or {}).get('edge_voice') == AVA,
)

# === 2. Voice notes use the chosen voice whenever it can read the text ===
VI_TEXT = 'Chào chị, đơn hàng đã giao xong.'
EN_TEXT = 'Your order has been delivered.'
pick = voice_note.pick_voice
check(
    'a voice the tool names itself still takes priority',
    pick(VI_TEXT, 'vi-VN-NamMinhNeural', AVA) == 'vi-VN-NamMinhNeural',
)
# Vietnamese goes to a Vietnamese voice and English to an English one, keeping the gender of the
# voice that was chosen. Each row: label, text, chosen voice, expected voice.
cases = [
    ('Vietnamese text, female English voice chosen: Hoai My', VI_TEXT, AVA, 'vi-VN-HoaiMyNeural'),
    (
        'Vietnamese text, male English voice chosen: Nam Minh',
        VI_TEXT,
        'en-US-BrianMultilingualNeural',
        'vi-VN-NamMinhNeural',
    ),
    (
        'a chosen multilingual voice reads the English',
        EN_TEXT,
        'en-US-AndrewMultilingualNeural',
        'en-US-AndrewMultilingualNeural',
    ),
    (
        'a chosen Vietnamese voice reads the Vietnamese',
        VI_TEXT,
        'vi-VN-NamMinhNeural',
        'vi-VN-NamMinhNeural',
    ),
    ('English text, Hoai My chosen: Emma', EN_TEXT, 'vi-VN-HoaiMyNeural', voice_note.DEFAULT_VOICE),
    (
        'English text, Nam Minh chosen: Andrew',
        EN_TEXT,
        'vi-VN-NamMinhNeural',
        'en-US-AndrewMultilingualNeural',
    ),
]
for label, text, chosen, expected in cases:
    check(label, pick(text, '', chosen) == expected)
check(
    "with 'auto' or no choice the old behaviour stays",
    pick(VI_TEXT, '', 'auto') == voice_note.VI_VOICE and pick(VI_TEXT) == voice_note.VI_VOICE,
)
check('make() takes the chosen voice from settings', voice_note._chosen_edge_voice() == AVA)

# === 3. Each live voice is tagged male or female ===
catalog = read_repo('dashboard/voice-catalog.js')
gender = {name.lower(): g for name, g in re.findall(r'["\']?([A-Za-z-]+)["\']?:\s*["\']([fmn])["\']', catalog)}
offered = {v.lower() for prov in voice_live.PROVIDERS.values() for v in prov.get('voices') or []}
untagged = sorted(v for v in offered if v not in gender)
check(
    'voice-catalog.js gives a gender to every live voice the server offers', not untagged, untagged
)
neutral = sorted(v for v in offered if gender.get(v) == 'n')
check('alloy is the one neutral voice', neutral == ['alloy'], neutral)
openai_list = re.search(
    r'OPENAI_TTS_VOICES = \[([^\]]*)\]', read_repo('dashboard/console.js')
).group(1)
openai_untagged = [v for v in re.findall(r'"([a-z]+)"', openai_list) if v not in gender]
check('each OpenAI reading voice has a gender', not openai_untagged, openai_untagged)
edge_select = re.search(
    r'<select id="voiceSel".*?</select>', read_repo('dashboard/index.html'), re.S
)
edge_untagged = [
    v for v in re.findall(r'value="([^"]+)"', edge_select.group(0)) if v.lower() not in gender
]
check('each Edge voice in the list has a gender', not edge_untagged, edge_untagged)

for rel in (
    'server/voice_note.py',
    'dashboard/voice-catalog.js',
    'tests/python/test_giong_nam_nu.py',
):
    text = read_repo(rel)
    check('no em or en dash in ' + rel, chr(0x2014) not in text and chr(0x2013) not in text)

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nPASS')
