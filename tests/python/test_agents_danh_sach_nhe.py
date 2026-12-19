"""The assistant list does NOT drag along every assistant's system prompt.

    python tests/run.py agents_danh_sach_nhe

The bug: opening the Colleagues page from the mascot menu still lagged, while switching brain or
switching between assistants did not. The only difference: those two paths reuse a list already in
memory, while the mascot path builds the page COLD and has to call GET /agents.

Measured on a brain with 14 assistants and realistic prompts: 366 KB. Without the system prompts it
is 2.9 KB, so 99% of the bytes are something the left column NEVER shows (it only draws name, role,
group, avatar). On a dev machine over localhost 366 KB goes unnoticed; over a home network it
leaves the left column blank for a full second.

The prompt must still be available, but only for the one assistant open in the editor: GET
/agents/get."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import pathlib
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agnhe-')

import main  # noqa: E402

failed = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


BRAIN_DIR = pathlib.Path(tempfile.mkdtemp(prefix='naota-brain-agnhe-'))
(BRAIN_DIR / 'agents').mkdir(parents=True)
LONG_PROMPT = ('Bạn là trợ lý chuyên trách. ' * 120 + '\n') * 6
for n in range(14):
    (BRAIN_DIR / 'agents' / f'tro-ly-{n}.md').write_text(
        f'---\ntype: agent\nname: Trợ lý {n}\nslug: tro-ly-{n}\nrole: vai {n}\n'
        f'group: Nhóm {n % 4}\n---\n{LONG_PROMPT}',
        encoding='utf-8',
    )


# Part 1, the pure core: the kem_prompt flag decides whether each assistant's prompt is included.
full = main.agents_index(str(BRAIN_DIR))
slim = main.agents_index(str(BRAIN_DIR), kem_prompt=False)
record('mặc định vẫn kèm prompt', all('prompt' in agent for agent in full))
record('kem_prompt=False bỏ hẳn khoá prompt', all('prompt' not in agent for agent in slim))
record(
    'bỏ prompt KHÔNG làm mất thứ cột trái cần',
    all(
        set(agent)
        == {
            'slug',
            'name',
            'role',
            'skills',
            'model',
            'group',
            'tags',
            'tag_keys',
            'model_provider',
            'chatgpt_voice',
            'pinned',
            'avatar',
            'last_chat_at',
        }
        for agent in slim
    ),
)

# Tags travel WITH the light list (the left column filters by tag), so no separate request per agent.
record(
    'danh sách nhẹ mang tag; file cũ chỉ có group đọc thành đúng một tag',
    all(agent['tags'] == [f"Nhóm {int(agent['slug'].rsplit('-', 1)[1]) % 4}"] for agent in slim),
)

_size_of = lambda ds: len(json.dumps({'agents': ds}, ensure_ascii=False).encode())  # noqa: E731
record(
    f'bản nhẹ nhỏ hơn 5% bản đầy ({_size_of(slim)} / {_size_of(full)} byte)',
    _size_of(slim) < _size_of(full) * 0.05,
)


# Part 2, over HTTP.
from fastapi.testclient import TestClient  # noqa: E402
from urllib.parse import quote  # noqa: E402


# The base_url must be a host that web_security allows, otherwise every call answers 403.
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
brain_q = quote(str(BRAIN_DIR), safe='')

resp = client.get(f'/agents?brain={brain_q}')
record(
    'GET /agents không tham số: GIỮ prompt (dashboard cũ trong cache vẫn đọc nó)',
    resp.status_code == 200 and 'prompt' in resp.json()['agents'][0],
)
resp_no_prompt = client.get(f'/agents?brain={brain_q}&prompt=0')
record(
    'GET /agents?prompt=0: bỏ prompt',
    resp_no_prompt.status_code == 200 and 'prompt' not in resp_no_prompt.json()['agents'][0],
)
record('và nhẹ hơn hẳn', len(resp_no_prompt.content) < len(resp.content) * 0.05)

got = client.get(f'/agents/get?slug=tro-ly-3&brain={brain_q}')
record(
    'GET /agents/get trả đúng trợ lý kèm prompt đầy đủ',
    got.status_code == 200
    and got.json().get('name') == 'Trợ lý 3'
    and got.json().get('prompt', '').startswith('Bạn là trợ lý'),
)
record(
    'mọi khoá của bản nhẹ (trừ last_chat_at) đều có trong /agents/get, để trình sửa ghép được',
    set(resp_no_prompt.json()['agents'][0]) - {'last_chat_at'} <= set(got.json()),
)
record(
    'trợ lý không có: 404 chứ không phải 200 rỗng',
    client.get(f'/agents/get?slug=khong-co-dau&brain={brain_q}').status_code == 404,
)

# The slug goes from the URL straight into a file name, so this is the door to files outside the
# agents folder.
record(
    'slug leo thư mục bị chặn',
    client.get(f'/agents/get?slug=../../../etc/passwd&brain={brain_q}').status_code == 404,
)

print()
sys.exit(1 if failed else 0)
