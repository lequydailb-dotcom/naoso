"""Background jobs on an API-key engine send a short rule set instead of CLAUDE.md
(token saving, phase 3, 2026-11-18).

On 18/11/2026 the owner picked option 2: a Kanban job, loop or reminder on an API key sends
`background_prompt.CONTRACT` where CLAUDE.md would go, at the saving levels, for a share of jobs
to begin with. What is checked:
  1. CLAUDE.md is unchanged since the contract was compared with it (a new rule gets read first).
  2. Only the CLAUDE.md head is replaced; the rest of the prompt, an assistant's role included,
     stays byte for byte.
  3. Only Kanban jobs, loops and reminders; learning, workflows, teams and side work keep theirs.
  4. The switches: the Off level, the env variable, the share of jobs; one Kanban job always
     lands on the same variant.
  5. The contract keeps the rules about acting, and has no em dash.
  6. Only the API background engine is wired to it; subscription engines are untouched.
  7. The real background prompt begins with CLAUDE.md, so the swap does happen in practice.
"""

from _paths import ROOT, SERVER  # noqa: E402  (also puts server/ on sys.path)
import hashlib
import os
import tempfile
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bgp-')
os.environ.pop('NAOTA_BG_LEAN_PROMPT', None)

import background_prompt  # noqa: E402
import config as cfg  # noqa: E402

failed = []


def check(label, passed, detail=None):
    suffix = '' if passed or detail is None else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def lean_env(value):
    return patch.dict(os.environ, {'NAOTA_BG_LEAN_PROMPT': value})


# ---- 1. CLAUDE.md has been reviewed ----
current_hash = hashlib.sha256((ROOT / 'CLAUDE.md').read_bytes()).hexdigest()
check(
    'CLAUDE.md is the one the background contract was checked against '
    '(it changed: read the new rule, carry it into background_prompt.CONTRACT if a background '
    'job needs it, then set REVIEWED_CLAUDE_MD_SHA256 to the new hash)',
    current_hash == background_prompt.REVIEWED_CLAUDE_MD_SHA256,
    current_hash,
)

# ---- 2. only the CLAUDE.md head is replaced ----
claude_md = background_prompt.claude_md()
check('CLAUDE.md is read', len(claude_md) > 20_000, len(claude_md))
rest_of_prompt = (
    '\n\n# === HỒ SƠ NGƯỜI DÙNG ===\nprofile\n\n# === NGÔN NGỮ ===\nlang rules\n\n'
    '# Persona\nYou are Lan.'
)
full_prompt = claude_md + rest_of_prompt
short_prompt = background_prompt.CONTRACT + rest_of_prompt
check(
    'the lean prompt is the contract plus the rest, byte for byte',
    background_prompt.lean(full_prompt) == short_prompt,
)
check(
    'a prompt that does not start with CLAUDE.md is left alone',
    background_prompt.lean('You are Lan, an assistant.\n' + claude_md) is None,
)
check('an empty prompt is left alone', background_prompt.lean('') is None)

# ---- 3. which jobs ----
SHORTENED_TAGS = (
    'dispatch:t_1:execute',
    'dispatch:t_1:specifier',
    'reminder',
    'reminder:r_9',
    'loop',
    'loop-main',
)
KEPT_TAGS = (
    'learn',
    'curator',
    'workflow',
    'team',
    'next-prompt',
    'reply-policy',
    'ingest',
    'habit-coach',
    'auto-background',
    'gh-review',
    'aux',
    '',
)
with lean_env('1'):
    for tag in SHORTENED_TAGS:
        check(
            f"job '{tag}' gets the short rules",
            background_prompt.for_api(full_prompt, tag, 'job text') == short_prompt,
        )
    for tag in KEPT_TAGS:
        check(
            f"'{tag or 'no tag'}' keeps its prompt",
            background_prompt.for_api(full_prompt, tag, 'job text') == full_prompt,
        )
    check(
        "a Kanban job given to an assistant keeps the assistant's role",
        background_prompt.for_api(full_prompt, 'dispatch:t_2:execute').endswith(
            '# Persona\nYou are Lan.'
        ),
    )


# ---- 4. the switches ----
def update_runtime_settings(change):
    settings = cfg.read_settings()
    change(settings.setdefault('context_runtime', {}))
    cfg.write_settings(settings)


def set_level(level, source='user'):
    update_runtime_settings(
        lambda runtime: runtime.__setitem__('preset_choice', {'level': level, 'source': source})
    )


def set_share(basis_points):
    update_runtime_settings(
        lambda runtime: runtime.__setitem__(
            'background_prompt', {'allocation_basis_points': basis_points}
        )
    )


def loop_prompt():
    return background_prompt.for_api(full_prompt, 'loop')


def kanban_tags(count):
    return [f'dispatch:t_{index}:execute' for index in range(count)]


set_level('max')
with lean_env('0'):
    check('NAOTA_BG_LEAN_PROMPT=0 keeps the full prompt', loop_prompt() == full_prompt)
set_level('off')
with lean_env('1'):
    check(
        'the Off saving level keeps the full prompt, even with the env on',
        loop_prompt() == full_prompt,
    )
set_level('off', source='auto')
with lean_env('1'):
    check("only the owner's own choice of Off counts", loop_prompt() != full_prompt)
set_level('saving')
set_share(0)
check(
    'a share of 0 keeps every job full',
    all(background_prompt.for_api(full_prompt, tag) == full_prompt for tag in kanban_tags(200)),
)
set_share(10_000)
check(
    'a share of 100% makes every job short',
    all(background_prompt.for_api(full_prompt, tag) != full_prompt for tag in kanban_tags(200)),
)
update_runtime_settings(lambda runtime: runtime.pop('background_prompt', None))
share = sum(background_prompt.assigned(tag) for tag in kanban_tags(4000)) / 4000
check('by default about 10% of jobs', 0.07 <= share <= 0.13, share)
one_job_phases = ('specifier', 'execute', 'accept', 'execute')
check(
    'one Kanban job gets the same variant on every run (specifier, execute, retries)',
    len({background_prompt.assigned(f'dispatch:t_77:{phase}') for phase in one_job_phases}) == 1,
)
loop_text = 'Mỗi vòng: kiểm tra đơn POS mới' + ('.' * 400)
check(
    'one loop gets the same variant every iteration',
    len({background_prompt.assigned('loop', loop_text + str(index)) for index in range(20)}) == 1,
)

# ---- 5. the contract ----
contract = background_prompt.CONTRACT
REQUIRED_IN_CONTRACT = (
    ('`full`', 'permission level full'),
    ('`auto`', 'permission level auto'),
    ('`suggest`', 'permission level suggest'),
    ('cannot be undone', 'outside actions are final'),
    ('never invent numbers', 'real data only'),
    ('only after the tool returned success', 'confirm only on success'),
    ('[[NEEDS_INPUT]]', "a Kanban job's own way to ask"),
    ('does not ask', 'a full reminder does not ask'),
    ('Naota/index.md', 'duplicate check'),
    ('naota-builder', 'templates from the skill'),
    ('`agents/<slug>.md`', 'flat agent path'),
    ('never `Naota/agents|workflows`', 'old path banned'),
    ('1,024 characters', 'description cap'),
    ('`enabled: false`', 'new loop and plugin off'),
    ('`naota_plugin`', 'plugins through the tool'),
    ('`min_mode`', 'plugin permission'),
    ('`owner_chat`', 'loop result recipient'),
    ('`chat_id`', 'job result recipient'),
    ('Data Cache', 'cache rules'),
    ('zalo_send_message', 'Zalo tools'),
    ('`threadId`', 'Zalo thread check'),
    ('naota_zalo_send', 'the old Zalo tool named as banned'),
    ('naota_generate_image', 'images'),
    ('naota_job', 'long shell work'),
    ('I will report back', 'no empty promises'),
    ('orchestration is', 'queued is not running'),
    ('NAOTA_LESSON', 'agent lessons'),
    ('memory/facts/', 'memory rules'),
    ('U+2014', 'the em dash ban'),
    ('NGÔN NGỮ', 'language follows the block'),
)
for phrase, purpose in REQUIRED_IN_CONTRACT:
    check(f'the contract keeps: {purpose}', phrase in contract, phrase)
check(
    'the contract has no em or en dash',
    chr(0x2014) not in contract and chr(0x2013) not in contract,
)
check(
    'the contract is far shorter than CLAUDE.md',
    len(contract) < 0.35 * len(claude_md),
    (len(contract), len(claude_md)),
)

# ---- 6. wiring ----
aux_source = (SERVER / 'aux_engine.py').read_text(encoding='utf-8')
check(
    'the API background engine sends the result of for_api',
    "system_text = background_prompt.for_api(self.system_prompt or '', self.tag, prompt)"
    in aux_source,
)
check(
    'and nothing else in aux_engine calls it (subscription engines keep CLAUDE.md)',
    aux_source.count('for_api(') == 1,
)

# ---- 7. in practice ----
import main  # noqa: E402

real_prompt = main._background_system_prompt('brain')
check('the real background prompt starts with CLAUDE.md', real_prompt.startswith(claude_md))
shortened = background_prompt.lean(real_prompt)
check(
    'so the swap happens, and it saves more than half',
    shortened is not None and len(shortened) < 0.5 * len(real_prompt),
    (len(real_prompt), len(shortened or '')),
)
check(
    'everything after CLAUDE.md stays',
    shortened is not None and shortened.endswith(real_prompt[len(claude_md) :]),
)

set_share(10_000)
runs_before = (background_prompt.stats().get('loop') or {}).get('runs', 0)
background_prompt.for_api(real_prompt, 'loop', 'x')
tally = background_prompt.stats().get('loop') or {}
saved_chars = tally.get('chars_full', 0) - tally.get('chars_sent', 0)
check(
    'a short run is tallied with what it saved',
    tally.get('runs') == runs_before + 1 and saved_chars > 15_000,
    tally,
)

print()
if failed:
    print(f'{len(failed)} FAIL')
    raise SystemExit(1)
print('all ok')
