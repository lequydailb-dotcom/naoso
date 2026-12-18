"""What a Graph tool hands back to the model must carry no credential, not even one hidden in a
nested paging link."""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import copy
import importlib.util
import json
from urllib.parse import parse_qs, urlsplit

from graph_output import sanitize_graph_output

GRAPH = 'https://graph.facebook.com/v25.0'
GRAPH_PLUGINS = ('meta-pages-graph', 'meta-ads-graph')

# A feed page as Graph returns it, with a token planted in every place one can hide: a nested
# comment paging link, a percent-encoded query key, an appsecret proof and plain nested fields.
FEED_RESPONSE = {
    'data': [
        {
            'id': 'P1_1',
            'message': 'Public post',
            'comments': {
                'data': [],
                'paging': {'next': GRAPH + '/c?after=a%2Bb&access_token=FAKE_PAGE'},
            },
        }
    ],
    'paging': {
        'cursors': {'before': 'B', 'after': 'A'},
        'next': GRAPH + '/feed?%61ccess_token=FAKE_USER&limit=1&after=A',
        'previous': GRAPH + '/feed?before=B&appsecret_proof=FAKE_PROOF',
    },
    'nested': [{'access_token': 'FAKE_NESTED', 'refresh_token': 'FAKE_REFRESH', 'count': 4}],
}
GRAPH_ERROR = {
    'error': {
        'message': 'Failed https://graph.facebook.com/a?access_token=FAKE_ERROR&limit=2',
        'code': 190,
    }
}


def load_plugin(slug):
    """Import a system plugin straight from its folder, the way the server loads it."""
    location = ROOT / 'system/plugins' / slug / 'plugin.py'
    spec = importlib.util.spec_from_file_location(slug, location)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_formatter(slug):
    plugin = load_plugin(slug)
    text = plugin._fmt(FEED_RESPONSE)
    assert 'FAKE_' not in text, (slug, 'credential leak')
    cleaned = json.loads(text)
    # Paging must still work after cleaning: cursors and the harmless query keys survive.
    assert cleaned['paging']['cursors'] == {'before': 'B', 'after': 'A'}
    next_query = parse_qs(urlsplit(cleaned['paging']['next']).query)
    assert next_query == {'limit': ['1'], 'after': ['A']}
    assert cleaned['data'][0]['message'] == 'Public post'
    assert cleaned['nested'] == [{'count': 4}]
    error_text = plugin._fmt(GRAPH_ERROR)
    assert (
        error_text.startswith('ERROR:')
        and 'FAKE_ERROR' not in error_text
        and 'limit=2' in error_text
    )
    print('PASS', slug, 'nested paging, fields, errors, cursor preservation')


def check_plain_sanitizer():
    assert 'FAKE_AUTH' not in sanitize_graph_output('Authorization: Bearer FAKE_AUTH')
    assert 'FAKE_PARAM' not in sanitize_graph_output('Request access_token=FAKE_PARAM failed')
    harmless = {'id': 1, 'ok': True, 'data': None}
    assert sanitize_graph_output(harmless) == {'id': 1, 'ok': True, 'data': None}


async def check_read_handlers():
    """The real posts/comments handlers, fed the dirty response, must return it cleaned."""
    plugin = load_plugin('meta-pages-graph')

    async def fake_user_token():
        return 'FAKE_USER'

    async def fake_page(*args):
        return 'P1', 'FAKE_PAGE', 'Page', None

    async def fake_graph_get(*args):
        return FEED_RESPONSE

    plugin._token = fake_user_token
    plugin._resolve_page = fake_page
    plugin._get = fake_graph_get
    handler_calls = (
        (plugin._posts, {'page_id': 'P1'}),
        (plugin._comments, {'post_id': 'P1_1'}),
    )
    for handler, arguments in handler_calls:
        assert 'FAKE_' not in await handler(arguments, None)
    print('PASS real posts and comments handlers sanitize their responses')


def main():
    original = copy.deepcopy(FEED_RESPONSE)
    for slug in GRAPH_PLUGINS:
        check_formatter(slug)
    # Cleaning works on a copy: the internal data still needs its tokens for the next call.
    assert FEED_RESPONSE == original, 'Sanitization mutated internal token-bearing API data'
    check_plain_sanitizer()
    asyncio.run(check_read_handlers())
    print('ALL PASS')


if __name__ == '__main__':
    main()
