"""An agent's avatar lives in the agent file, is saved through the API, and survives an edit from
an older client that sends no avatar fields."""

from _paths import ROOT, SERVER  # noqa: F401
import os
import tempfile
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-avatar-test-'))
os.environ.update(
    {
        'NAOTA_STATE_DIR': str(STATE),
        'BRAINS_DIR': str(STATE / 'brains'),
        'NAOTA_SESSIONS_DB': str(STATE / 'sessions.db'),
    }
)

import main  # noqa: E402
import agent_avatar  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# Only the two real endpoints on a throwaway store: no background jobs, no app engines.
mini_app = FastAPI()
mini_app.post('/agents')(main.save_agent)
mini_app.get('/agents')(main.list_agents)
client = TestClient(mini_app)


def save(**fields):
    form = {'name': 'Người viết', 'brain': 'brain'}
    form.update(fields)
    return client.post('/agents', data=form)


def frontmatter(agent_slug):
    return main._read_md(main._agents_dir('brain') / f'{agent_slug}.md')[0]


created = save(avatar_shape='pentagon', avatar_palette='pink')
assert created.status_code == 200 and created.json()['ok']
SLUG = created.json()['slug']


def avatar():
    listing = client.get('/agents', params={'brain': 'brain'}).json()['agents']
    return next(entry for entry in listing if entry['slug'] == SLUG)['avatar']


def saved_ok(**fields):
    return save(slug=SLUG, **fields).status_code == 200


assert avatar() == {'shape': 'pentagon', 'palette': 'pink'}
assert frontmatter(SLUG)['avatar'] == avatar()
assert saved_ok(role='Đã đổi vai')
assert avatar() == {'shape': 'pentagon', 'palette': 'pink'}
assert saved_ok(avatar_shape='cloud', avatar_palette='sage')
assert avatar() == {'shape': 'cloud', 'palette': 'sage'}
assert save(slug=SLUG, avatar_shape='<svg onload="alert(1)">').status_code == 400
assert avatar() == {'shape': 'cloud', 'palette': 'sage'}

assert save(name='Ngẫu nhiên', slug='random-avatar').status_code == 200
random_pick = frontmatter('random-avatar')['avatar']
assert random_pick['shape'] in agent_avatar.SHAPES
assert random_pick['palette'] in agent_avatar.PALETTES
assert agent_avatar.for_agent({}, 'old-agent') == agent_avatar.for_agent({}, 'old-agent')
assert agent_avatar.for_agent({'avatar': 'old-invalid-data'}, 'old-agent')

# The avatar settings share the mascot's editor. The eight added colours (cam, ruby...) used to
# get a 400 from the server.
assert saved_ok(avatar_palette='cam')
assert avatar()['palette'] == 'cam'

# A custom body colour by hex code, white/black/custom eyes, and an eye-size slider.
custom = save(
    slug=SLUG,
    avatar_palette='custom',
    avatar_color='#FA4F05',
    avatar_eye='custom',
    avatar_eye_color='#2A62B0',
    avatar_eye_size='1.3',
)
assert custom.status_code == 200, custom.text
expected_custom = {
    'shape': 'cloud',
    'palette': 'custom',
    'color': '#fa4f05',
    'eye': 'custom',
    'eyeColor': '#2a62b0',
    'eyeSize': 1.3,
}
assert avatar() == expected_custom, avatar()

# An older client editing the assistant sends no avatar keys, so everything stays.
assert saved_ok(role='Lại đổi vai')
assert avatar()['color'] == '#fa4f05' and avatar()['eyeSize'] == 1.3

# Back to a stock colour, black eyes and normal size: the extra codes go and the frontmatter
# shrinks again.
assert saved_ok(avatar_palette='jade', avatar_eye='den', avatar_eye_size='1')
TIDY = {'shape': 'cloud', 'palette': 'jade', 'eye': 'den'}
assert avatar() == TIDY, avatar()

# A junk colour code, an unknown eye colour or an eye size out of range is refused and nothing
# gets written.
REJECTED = [
    ({'avatar_palette': 'custom', 'avatar_color': 'red"><script>'}, 'avatar_color'),
    ({'avatar_palette': 'custom'}, 'avatar_color'),
    ({'avatar_eye': 'nau'}, 'avatar_eye'),
    ({'avatar_eye': 'custom'}, 'avatar_eye_color'),
    ({'avatar_eye_size': '9'}, 'avatar_eye_size'),
    ({'avatar_eye_size': 'nan'}, 'avatar_eye_size'),
]
for bad_fields, error_code in REJECTED:
    refused = save(slug=SLUG, **bad_fields)
    assert refused.status_code == 400 and refused.json()['error'] == error_code, (
        bad_fields,
        refused.text,
    )
assert avatar() == TIDY

# An old assistant with no saved avatar still gets its default from the original 12 colours
# (seed % 12), so adding colours to the library does not recolour every old assistant.
name_seed = sum(map(ord, 'old-agent'))
default_palette = agent_avatar.PALETTES_MAC_DINH[name_seed % 12]
assert agent_avatar.for_agent({}, 'old-agent')['palette'] == default_palette

# Broken frontmatter data never leaks out.
broken = {'avatar': {'palette': 'custom', 'color': 'xyz', 'eye': 'custom'}}
assert agent_avatar.for_agent(broken, 'x') == agent_avatar.for_agent({}, 'x')
print('OK - avatar API: persistence, legacy updates, random creation and invalid-input rejection')
