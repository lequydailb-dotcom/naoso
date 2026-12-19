"""Plan name catalog (2026-11-04): names of the plans on sale come from naota-store, not from code.

Run with: python tests/run.py plan_names

The owner asked on 2026-11-04 for the plan names of every provider to update on their own. Codex
only sends a code (`prolite` is the 100 dollar plan), so the readable names live in naota-store's
`plan-names.json`, which each machine downloads every 6 hours. Pinned here: reading never waits on
the network, anything malformed is dropped, and the order in which a name is chosen.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-plan-names-')
CATALOG_URL = 'https://kho.example/plan-names.json'
os.environ['NAOTA_PLAN_NAMES_URL'] = CATALOG_URL

import plan_names as pn  # noqa: E402
import plan_limits as pl  # noqa: E402

failures = []


def check(label, passed, detail=None):
    note = f'  [{detail}]' if detail is not None and not passed else ''
    print(('PASS: ' if passed else 'FAIL: ') + label + note)
    if not passed:
        failures.append(label)


CATALOG = {
    'format': 'naota-plan-names',
    'format_version': 1,
    'updated': '2026-11-04',
    'providers': {
        'codex': {
            'prolite': 'Pro',
            'plus': 'Plus',
            'PRO': 'Pro 20x',
            'x y': 'Hỏng',
            'go': '<script>',
            'team': 'Business',
        },
        'claude': {'pro': 'Pro'},
        'la': {'a': 'B'},
        'grok': 'khong-phai-bang',
    },
}
SAVED_AT = 1_000_000.0


def cleaning():
    """Only well-formed codes and names survive; unknown providers and wrong shapes go."""
    cleaned = pn.lam_sach(CATALOG)
    codex = cleaned.get('codex', {})
    check(
        'valid names are kept',
        codex.get('prolite') == 'Pro' and cleaned['codex']['team'] == 'Business',
        cleaned,
    )
    check('an upper-case code is lowered', cleaned['codex'].get('pro') == 'Pro 20x', cleaned)
    check('a code with a space is dropped', 'x y' not in cleaned['codex'])
    check('a name with odd characters is dropped', 'go' not in cleaned['codex'])
    check(
        'an unknown provider and a table of the wrong type are dropped',
        'la' not in cleaned and 'grok' not in cleaned,
        cleaned,
    )
    wrong_format = {'format': 'khac', 'providers': CATALOG['providers']}
    check('a different format gives nothing', pn.lam_sach(wrong_format) == {})
    check(
        'a newer format version gives nothing rather than half a read',
        pn.lam_sach(dict(CATALOG, format_version=2)) == {},
    )
    return cleaned


def reading_never_waits(cleaned):
    """Reads come from the saved copy; a stale copy starts exactly one background refresh."""
    refreshes = []
    pn._lam_moi_nen = refreshes.append
    check(
        'nothing saved yet: empty right away, one refresh started',
        pn.ten('codex', 'prolite') == '' and refreshes == [CATALOG_URL],
        refreshes,
    )
    pn._STATE['mem'] = None
    pn._ghi_cache({'fetched_at': SAVED_AT, 'url': CATALOG_URL, 'providers': cleaned})
    refreshes.clear()
    fresh = pn.bang(now=SAVED_AT + 60)
    check(
        'a saved copy still in date is read with no refresh',
        fresh.get('codex', {}).get('plus') == 'Plus' and refreshes == [],
        refreshes,
    )
    pn.bang(now=SAVED_AT + pn.TTL + 1)
    check(
        'a copy older than 6 hours is still served while a refresh starts',
        refreshes == [CATALOG_URL],
        refreshes,
    )
    pn._STATE['fail_at'] = SAVED_AT + pn.TTL + 1
    refreshes.clear()
    pn.bang(now=SAVED_AT + pn.TTL + 60)
    check('right after a failed download it waits 30 minutes to retry', refreshes == [], refreshes)
    pn._STATE['fail_at'] = 0.0

    os.environ['NAOTA_PLAN_NAMES_URL'] = 'https://kho-khac.example/plan-names.json'
    pn._STATE['mem'] = None
    check(
        "a different catalog URL never reuses the old catalog's copy",
        pn.bang(now=SAVED_AT + 60) == {},
    )
    os.environ.pop('NAOTA_PLAN_NAMES_URL')
    check(
        "the default catalog lives in NAOTA's own store",
        pn.url_danh_ba().startswith('https://raw.githubusercontent.com/vuongtex/naota-store/'),
    )
    os.environ['NAOTA_PLAN_NAMES_URL'] = ''
    check('an empty URL switches the catalog off', pn.bang() == {} and pn.url_danh_ba() == '')
    os.environ['NAOTA_PLAN_NAMES_URL'] = CATALOG_URL
    pn._STATE['mem'] = None


async def download_ok(url, tran=0, header=None):
    newer = dict(CATALOG, providers={'codex': {'prolite': 'Pro 5x'}})
    return json.dumps(newer).encode()


async def download_offline(url, tran=0, header=None):
    raise OSError('mất mạng')


def downloading():
    """A valid download replaces the copy; a failed one keeps the old copy."""
    import packs_fetch

    packs_fetch.tai = download_ok
    check(
        'a successful download is saved',
        pn.lam_moi() and pn.ten('codex', 'prolite') == 'Pro 5x',
    )
    packs_fetch.tai = download_offline
    check(
        'a failed download returns False and keeps the previous copy',
        not pn.lam_moi() and pn.ten('codex', 'prolite') == 'Pro 5x',
    )
    check('a failed download records when to retry', pn._STATE['fail_at'] > 0)


def name_priority():
    """How plan_limits.ten_goi chooses between the catalog and the code itself."""
    check('the catalog beats the tidied code', pl.ten_goi('prolite', 'codex') == 'Pro 5x')
    check('a code missing from the catalog is tidied', pl.ten_goi('promax', 'codex') == 'Promax')
    check('no provider given: the catalog is not consulted', pl.ten_goi('prolite') == 'Prolite')
    check(
        'a provider name that already has capitals is left as is',
        pl.ten_goi('SuperGrok', 'grok') == 'SuperGrok',
    )
    check('empty stays empty', pl.ten_goi('', 'codex') == '')


def wired_in():
    main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
    cli_source = (ROOT / 'server' / 'claude_cli.py').read_text(encoding='utf-8')
    check(
        'the quota loop looks names up per provider',
        'codex_plan = (meters.get("codex") or {}).get("goi") or oauth.get("plan") or ""'
        in main_source
        and 'plan_limits.ten_goi(codex_plan, "codex")' in main_source
        and 'plan_limits.ten_goi(grok_auth.get("plan") or "", "grok")' in main_source,
    )
    check(
        'the ChatGPT and Grok cards on the Models page use the catalog',
        '"plan": plan_limits.ten_goi(oauth.get("plan", ""), "codex")' in main_source
        and '"plan": plan_limits.ten_goi(grok.get("plan", ""), "grok")' in main_source,
    )
    check(
        'Claude: the name Anthropic sends still comes before the catalog',
        'plan_limits.ten_goi_claude(folder, email)' in cli_source
        and "plan_limits.ten_goi(goi, 'claude')" in cli_source,
    )
    valid = pn.ten_hop_le
    check(
        'the name rules match the ones used for Claude Code',
        valid('Pro 20x') and valid('Plus+') and not valid('x' * 41) and not valid('-Pro'),
    )


reading_never_waits(cleaning())
downloading()
name_priority()
wired_in()

if failures:
    raise SystemExit(f'{len(failures)} FAIL')
print('OK')
