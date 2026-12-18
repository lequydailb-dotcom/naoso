"""ChatGPT knows its effort ladder straight after a restart: Codex's own models cache is the
fallback source.

    python tests/run.py codex_models_cache        (no network, no Codex binary)

`codex_models.efforts_for` used to learn a model's ladder only after `model/list` had run in this
process. After every restart, a bot or background job set to a less common level (xhigh, minimal,
ultra) therefore ran at Codex's default until someone opened the Models page. Codex writes the same
ladders to `models_cache.json` in its home; that file is now read whenever the live list has not
run, read again only when it changes, and never raises.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
from pathlib import Path

CODEX_HOME = Path(tempfile.mkdtemp(prefix='naota-codex-home-'))
os.environ['CODEX_HOME'] = str(CODEX_HOME)

import codex_models as cm  # noqa: E402

failures = []


def check(label, passed, extra=''):
    detail = f'  [{extra}]' if extra and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


CACHE_FILE = CODEX_HOME / 'models_cache.json'


def write_cache_text(text):
    CACHE_FILE.write_text(text, encoding='utf-8')


def ladder(*efforts):
    return [{'effort': effort, 'description': f'{effort} effort'} for effort in efforts]


def shift_mtime(nanoseconds, base=None):
    """Move the cache file's mtime by `nanoseconds` relative to `base` (default: its own stat)."""
    base = base or CACHE_FILE.stat()
    os.utime(CACHE_FILE, ns=(base.st_atime_ns, base.st_mtime_ns + nanoseconds))


cm._EFFORTS.clear()
check('no cache file and no live list: the ladder is unknown', cm.efforts_for('gpt-5.5') == [])

cache = {
    'fetched_at': '2026-11-26T08:00:00Z',
    'client_version': '0.170.0',
    'models': [
        {
            'slug': 'gpt-5.5',
            'display_name': 'GPT-5.5',
            'supported_reasoning_levels': ladder('low', 'medium', 'high', 'xhigh'),
        },
        {'slug': 'gpt-5.5-mini', 'supported_reasoning_levels': ladder('minimal', 'low', 'medium')},
        {'slug': 'no-levels', 'supported_reasoning_levels': []},
        'not a model',
    ],
}
write_cache_text(json.dumps(cache))
check(
    "the ladder comes from Codex's own cache right after a restart",
    cm.efforts_for('gpt-5.5') == ['low', 'medium', 'high', 'xhigh'],
    cm.efforts_for('gpt-5.5'),
)
check(
    "so a rarer level is passed through: ultra maps to the model's top rung",
    cm.muc_cho('gpt-5.5', 'ultra') == 'xhigh',
)
check(
    'minimal is known for the model that has it',
    cm.muc_cho('gpt-5.5-mini', 'minimal') == 'minimal',
)
check(
    'a model without levels, or not in the cache, stays unknown',
    all(cm.efforts_for(slug) == [] for slug in ('no-levels', 'gpt-9', '')),
)

cm._EFFORTS['gpt-5.5'] = ['low', 'high']
check(
    'the live model/list answer wins over the cache',
    cm.efforts_for('gpt-5.5') == ['low', 'high'],
)
cm._EFFORTS.clear()

# Keyed on mtime: a file with the same size and mtime is not parsed again; a new mtime is.
original_stat = CACHE_FILE.stat()
write_cache_text(CACHE_FILE.read_text(encoding='utf-8').replace('"xhigh"', '"xhigg"'))
shift_mtime(0, base=original_stat)
check(
    'an unchanged file (same mtime and size) is not parsed again',
    cm.efforts_for('gpt-5.5')[-1] == 'xhigh',
)
shift_mtime(5_000_000_000, base=original_stat)
check(
    'a changed file is read again',
    cm.efforts_for('gpt-5.5')[-1] == 'xhigg',
    cm.efforts_for('gpt-5.5'),
)

BROKEN_CACHES = (
    ('half-written JSON', '{"models": [{"slug": "gpt-5.5", "supported_'),
    ('a list at the top', '[1, 2, 3]'),
    ('models not a list', '{"models": {"slug": "gpt-5.5"}}'),
    ('binary noise', '\x00\x01\x02'),
)
for label, raw in BROKEN_CACHES:
    write_cache_text(raw)
    shift_mtime(7_000_000_000)
    try:
        found = cm.efforts_for('gpt-5.5')
        check(f'{label}: no ladder, no exception', found == [], found)
    except Exception as e:  # noqa: BLE001
        check(f'{label}: no ladder, no exception', False, f'{type(e).__name__}: {e}')

CACHE_FILE.unlink()
check('the cache file removed: unknown again', cm.efforts_for('gpt-5.5') == [])
os.environ['CODEX_HOME'] = str(CODEX_HOME / 'missing-folder')
check('a Codex home that does not exist: unknown, no exception', cm.efforts_for('gpt-5.5') == [])

print()
print(f'RED {len(failures)}: ' + '; '.join(failures) if failures else 'GREEN: all passed')
sys.exit(1 if failures else 0)
