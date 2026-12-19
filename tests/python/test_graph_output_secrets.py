"""Graph tool output that reaches the model holds no credential, including one tucked inside a
nested paging link."""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import copy
import importlib.util
import json
from urllib.parse import parse_qs, urlsplit

from graph_output import sanitize_graph_output

BASE = 'https://graph.facebook.com/v25.0'
SLUGS = ('meta-pages-graph', 'meta-ads-graph')

# One feed page shaped like Graph's reply, with a token hidden everywhere one fits: the paging link
# of a nested comment list, a query key written in percent-encoding, an appsecret proof, and plain
# fields deeper down.
DIRTY_FEED = {
    'data': [
        {
            'id': 'P1_1',
            'message': 'Public post',
            'comments': {
                'data': [],
                'paging': {'next': f'{BASE}/c?after=a%2Bb&access_token=FAKE_PAGE'},
            },
        }
    ],
    'paging': {
        'cursors': {'before': 'B', 'after': 'A'},
        'next': f'{BASE}/feed?%61ccess_token=FAKE_USER&limit=1&after=A',
        'previous': f'{BASE}/feed?before=B&appsecret_proof=FAKE_PROOF',
    },
    'nested': [{'access_token': 'FAKE_NESTED', 'refresh_token': 'FAKE_REFRESH', 'count': 4}],
}
DIRTY_ERROR = {
    'error': {
        'message': 'Failed https://graph.facebook.com/a?access_token=FAKE_ERROR&limit=2',
        'code': 190,
    }
}


def import_system_plugin(slug):
    """Load a system plugin from its own folder, as the server does."""
    path = ROOT / 'system/plugins' / slug / 'plugin.py'
    spec = importlib.util.spec_from_file_location(slug, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def formatter_is_clean(slug):
    fmt = import_system_plugin(slug)._fmt
    out = fmt(DIRTY_FEED)
    assert 'FAKE_' not in out, (slug, 'credential leak')
    page = json.loads(out)
    # Cleaning must not break paging: the cursors and the harmless query keys are kept.
    assert page['paging']['cursors'] == {'before': 'B', 'after': 'A'}
    assert parse_qs(urlsplit(page['paging']['next']).query) == {'limit': ['1'], 'after': ['A']}
    assert page['data'][0]['message'] == 'Public post'
    assert page['nested'] == [{'count': 4}]
    err = fmt(DIRTY_ERROR)
    assert err.startswith('ERROR:') and 'FAKE_ERROR' not in err and 'limit=2' in err
    print('PASS', slug, 'nested paging, fields, errors, cursor preservation')


def plain_text_sanitizer():
    for dirty, secret in (
        ('Authorization: Bearer FAKE_AUTH', 'FAKE_AUTH'),
        ('Request access_token=FAKE_PARAM failed', 'FAKE_PARAM'),
    ):
        assert secret not in sanitize_graph_output(dirty)
    assert sanitize_graph_output({'id': 1, 'ok': True, 'data': None}) == {
        'id': 1,
        'ok': True,
        'data': None,
    }


async def handlers_are_clean():
    """Feed the dirty reply to the real posts and comments handlers; what they return is clean."""
    pages = import_system_plugin('meta-pages-graph')

    async def user_token():
        return 'FAKE_USER'

    async def page_lookup(*_args):
        return 'P1', 'FAKE_PAGE', 'Page', None

    async def graph_get(*_args):
        return DIRTY_FEED

    pages._token, pages._resolve_page, pages._get = user_token, page_lookup, graph_get
    for run_handler, args in (
        (pages._posts, {'page_id': 'P1'}),
        (pages._comments, {'post_id': 'P1_1'}),
    ):
        assert 'FAKE_' not in await run_handler(args, None)
    print('PASS real posts and comments handlers sanitize their responses')


def main():
    snapshot = copy.deepcopy(DIRTY_FEED)
    for slug in SLUGS:
        formatter_is_clean(slug)
    # The cleaner works on a copy, because the internal data still needs its tokens for the next call.
    assert DIRTY_FEED == snapshot, 'Sanitization mutated internal token-bearing API data'
    plain_text_sanitizer()
    asyncio.run(handlers_are_clean())
    print('ALL PASS')


if __name__ == '__main__':
    main()
