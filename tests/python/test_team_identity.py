"""Team chat T1, task 1 (team-chat-design spec, section 5.1).

    python tests/run.py team_identity

Every member gets a lasting identity without Resonance being switched on, and creating an agent
whose slug already exists is refused instead of quietly overwriting the old file.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-id-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-team-id-brain-'))
(BRAIN / 'agents').mkdir()

import main  # noqa: E402
import resonance_store as RS  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {extra}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


goals = RS.GoalStore()
brain_root = str(BRAIN.resolve())
as_owner = RS.Principal('owner', 'owner', brain_root)

# A lasting identity, independent of Resonance.
first = goals.agent_register(as_owner, 'lan')
check(
    'đăng ký: có mã bền, KHÔNG bật Cộng hưởng',
    first['agent_key'].startswith('ag_')
    and first['enabled'] is False
    and first['status'] == 'active',
    str(first),
)
second = goals.agent_register(as_owner, 'lan')
check(
    'đăng ký lần hai: cùng mã, không đổi version',
    second['agent_key'] == first['agent_key']
    and second['config_version'] == first['config_version'],
)
enabled = goals.agent_set_enabled(as_owner, 'lan', True)
check(
    'bật sau đó dùng đúng mã đã đăng ký',
    enabled['agent_key'] == first['agent_key'] and enabled['enabled'] is True,
)
while_enabled = goals.agent_register(as_owner, 'lan')
check(
    'đăng ký khi đã bật: không tắt, không đổi gì',
    while_enabled['enabled'] is True and while_enabled['agent_key'] == first['agent_key'],
)
goals.agent_retire(as_owner, 'lan')
after_retire = goals.agent_register(as_owner, 'lan')
check(
    'đã nghỉ thì đăng ký lại cấp mã MỚI, tắt',
    after_retire['agent_key'] != first['agent_key'] and after_retire['enabled'] is False,
)
try:
    goals.agent_register(RS.Principal('agent', 'ag_x', brain_root), 'khac')
    check('agent không tự đăng ký được', False)
except PermissionError:
    check('agent không tự đăng ký được', True)

# Creating an agent over an existing slug must not overwrite it.
client = TestClient(main.app, base_url='http://127.0.0.1:8080')


def post_agent(**fields):
    return client.post('/agents', data={'name': 'Mây Work', 'brain': str(BRAIN), **fields})


created = post_agent(role='vai cũ', prompt='lời nhắc cũ')
check(
    'tạo mới: 200',
    created.status_code == 200 and created.json().get('slug') == 'may-work',
    created.text,
)
agent_file = BRAIN / 'agents' / 'may-work.md'
original_bytes = agent_file.read_bytes()
clash = post_agent(role='vai mới', prompt='lời nhắc mới')
check(
    'tạo trùng slug (không gửi slug): 409, có mã lỗi và gợi ý slug khác',
    clash.status_code == 409
    and clash.json().get('code') == 'slug_taken'
    and clash.json().get('suggest') == 'may-work-2',
    clash.text,
)
check('file cũ giữ nguyên từng byte', agent_file.read_bytes() == original_bytes)
edited = post_agent(slug='may-work', role='vai sửa')
check(
    'sửa (có gửi slug): 200 như cũ',
    edited.status_code == 200 and 'vai sửa' in agent_file.read_text(encoding='utf-8'),
    edited.text,
)
raise SystemExit(1 if failures else 0)
