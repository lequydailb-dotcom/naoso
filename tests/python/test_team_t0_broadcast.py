"""Team chat T0: turning a Resonance assistant on or off, or confirming it, broadcasts a
`resonance_agents` packet over the WebSocket so other open tabs reload their list.

    python tests/run.py team_t0_broadcast

No model is called. A failed request (404) broadcasts nothing, and a broken broadcast never
spoils the owner's own command.
"""

from _paths import SERVER  # noqa: E402,F401  - puts server/ on sys.path
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-t0-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-t0-brain-'))
AGENT_FILE = BRAIN / 'agents' / 'viet-bai.md'
AGENT_FILE.parent.mkdir()
AGENT_FILE.write_text('---\nname: Viết bài\n---\nBạn viết bài.\n', encoding='utf-8', newline='\n')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {extra}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


broadcasts = []


async def capture_publish(event):
    broadcasts.append(event)


async def failing_publish(event):
    raise RuntimeError('socket chết')


def broadcast_types():
    return [event.get('type') for event in broadcasts]


main._CHAT_RUNTIME.publish = capture_publish
client = TestClient(main.app, base_url='http://127.0.0.1:8080')


def toggle(slug, enabled):
    return client.post(
        f'/resonance/agents/toggle?brain={BRAIN}', json={'slug': slug, 'enabled': enabled}
    )


def listed_agents():
    return client.get(f'/resonance/agents?brain={BRAIN}').json()['agents']


reply = toggle('viet-bai', True)
check('switching on answers 200', reply.status_code == 200 and reply.json().get('ok'), reply.text)
check(
    'switching on broadcasts exactly one resonance_agents packet',
    broadcast_types() == ['resonance_agents'],
    str(broadcasts),
)
broadcasts.clear()

reply = toggle('khong-co', True)
check(
    'a 404 broadcasts nothing',
    reply.status_code == 404 and broadcasts == [],
    f'{reply.status_code} {broadcasts}',
)
reply = toggle('viet-bai', False)
check(
    'switching off broadcasts a packet',
    reply.status_code == 200 and broadcast_types() == ['resonance_agents'],
    str(broadcasts),
)
broadcasts.clear()

# Confirming a `missing` assistant broadcasts too. The file disappears (the host marks it missing
# when it next reads the list), comes back, and the owner clicks "Đúng trợ lý cũ".
# 2026-11-11: Auto is switched back on first. With Auto off and no open goal the host restores
# the assistant on its own once the file returns (nothing to decide), leaving nothing to confirm.
toggle('viet-bai', True)
parked = BRAIN / 'viet-bai.tmp'
AGENT_FILE.rename(parked)
listed_agents()
parked.rename(AGENT_FILE)
agent_key = next(a for a in listed_agents() if a['slug'] == 'viet-bai')['agent_key']
broadcasts.clear()
reply = client.post(
    f'/resonance/agents/confirm?brain={BRAIN}', json={'agent_key': agent_key, 'same': True}
)
check(
    'confirming a missing assistant answers 200 and broadcasts',
    reply.status_code == 200 and broadcast_types() == ['resonance_agents'],
    f'{reply.status_code} {reply.text} {broadcasts}',
)
broadcasts.clear()

main._CHAT_RUNTIME.publish = failing_publish
reply = toggle('viet-bai', True)
check(
    "a failing broadcast still lets the owner's command succeed",
    reply.status_code == 200 and reply.json().get('ok'),
    reply.text,
)
raise SystemExit(1 if failures else 0)
