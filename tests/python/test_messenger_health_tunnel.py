"""Messenger health plugin and the quick tunnel: which callback it expects, and whether it answers.

Offline: no real HTTP request is made and no account is written.
"""

from _paths import ROOT

import asyncio
import importlib.util
import json
import sys
import types
import unittest
from unittest.mock import patch

import httpx

_plugin_spec = importlib.util.spec_from_file_location(
    'messenger_health_tunnel', ROOT / 'system/plugins/messenger-health/plugin.py'
)
health = importlib.util.module_from_spec(_plugin_spec)
_plugin_spec.loader.exec_module(health)

STALE_CALLBACK = 'https://old.trycloudflare.com/ext/inbox-receiver/messenger/webhook'
LIVE_CALLBACK = 'https://new.trycloudflare.com/ext/inbox-receiver/messenger/webhook'
SECRET_MARK = 'PRIVATE_SENTINEL'


class FakeHttpClient:
    """Stands in for httpx.AsyncClient; every GET answers `status` or fails to connect."""

    def __init__(self, status, connect_error=False):
        self.status = status
        self.connect_error = connect_error
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        pass

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.connect_error:
            raise httpx.ConnectError(SECRET_MARK)
        return types.SimpleNamespace(status_code=self.status)


def two_stale_accounts():
    return [
        {
            'id': account_id,
            'channel': 'messenger',
            'label': account_id,
            'meta': {'app_id': 'app', 'webhook_url': STALE_CALLBACK},
        }
        for account_id in ('a', 'b')
    ]


class QuickTunnelCallbackTests(unittest.TestCase):
    def setUp(self):
        self.tunnel = {
            'enabled': True,
            'mode': 'quick',
            'state': 'running',
            'url': 'https://new.trycloudflare.com',
        }
        manager = types.SimpleNamespace(status=lambda: self.tunnel)
        fake_module = types.SimpleNamespace(MANAGER=manager)
        swap = patch.dict(sys.modules, {'remote_tunnel': fake_module})
        swap.start()
        self.addCleanup(swap.stop)

    def reachable(self, client):
        return asyncio.run(health._webhook_reachable(client, LIVE_CALLBACK))

    def test_running_tunnel_keeps_the_extension_path(self):
        self.assertEqual(health._expected_webhook_url(STALE_CALLBACK), LIVE_CALLBACK)
        self.assertEqual(
            health._expected_webhook_url(STALE_CALLBACK + '?v=2'), LIVE_CALLBACK + '?v=2'
        )

    def test_own_domain_callback_stays_as_is(self):
        own = 'https://owned.example/messenger/webhook'
        self.assertEqual(health._expected_webhook_url(own), own)

    def test_tunnel_that_is_off_or_not_quick_is_ignored(self):
        changes = (('enabled', False), ('mode', 'token'), ('state', 'starting'))
        for key, replacement in changes:
            with self.subTest(field=key):
                original = self.tunnel[key]
                self.tunnel[key] = replacement
                self.assertEqual(health._expected_webhook_url(STALE_CALLBACK), STALE_CALLBACK)
                self.tunnel[key] = original

    def test_suspicious_tunnel_address_is_ignored(self):
        suspicious = (
            'http://new.trycloudflare.com',
            'https://trycloudflare.com.evil.example',
            'https://u:p@new.trycloudflare.com',
            'https://new.trycloudflare.com:1234',
            'https://new.trycloudflare.com/other',
            'https://new.trycloudflare.com/?secret=1',
        )
        for address in suspicious:
            with self.subTest(url=address):
                self.tunnel['url'] = address
                self.assertEqual(health._expected_webhook_url(STALE_CALLBACK), STALE_CALLBACK)

    def test_unsigned_probe_rejection_still_counts_as_reachable(self):
        for status in (200, 400, 403, 405):
            client = FakeHttpClient(status)
            self.assertTrue(self.reachable(client)['ok'])
            expected_call = (LIVE_CALLBACK, {'timeout': 8, 'follow_redirects': False})
            self.assertEqual(client.calls, [expected_call])

    def test_redirect_missing_page_and_gateway_errors_are_unreachable(self):
        for status in (302, 404, 502, 503, 530):
            self.assertFalse(self.reachable(FakeHttpClient(status))['ok'])

    def test_connect_error_report_leaks_nothing(self):
        outcome = self.reachable(FakeHttpClient(200, connect_error=True))
        self.assertFalse(outcome['ok'])
        self.assertNotIn(SECRET_MARK, json.dumps(outcome))

    def run_plugin(self, repair=False, status=403, save_ok=True):
        """Run the plugin over two Pages whose saved callback points at the stale tunnel."""
        accounts = two_stale_accounts()
        saved, repaired, checked = [], [], []
        self.inbound_calls = []

        def update_account(account_id, change):
            saved.append((account_id, change))
            return save_ok, ''

        async def run_checks(client, page, token, secret, app, url, running):
            checked.append(url)
            healthy = bool(repaired) or url == STALE_CALLBACK
            row = {'label': 'Webhook', 'ok': healthy, 'detail': STALE_CALLBACK, 'fix': 'repair'}
            return {'ok': healthy, 'page_name': page, 'items': [row]}

        async def repair_page(client, page, token, app, secret, url, verify):
            repaired.append(url)
            return {'errors': []}

        async def inbound_check(client, account, page, token, secret, repair=False):
            self.inbound_calls.append((account, repair))
            row = {'label': 'Inbound', 'ok': True, 'detail': '', 'fix': ''}
            return {'item': row, 'missed': [], 'caught_up': 0}

        def credentials(token):
            return {'page_id': token, 'access_token': SECRET_MARK, 'app_secret': SECRET_MARK}

        stand_ins = {
            'channel_accounts': types.SimpleNamespace(
                list_accounts=lambda **filters: accounts,
                get_token=lambda account_id: account_id,
                update_account=update_account,
            ),
            'chatbot_store': types.SimpleNamespace(bots_using_account=lambda account_id: []),
            'config': types.SimpleNamespace(
                read_settings=lambda: {'messenger': {'verify_token': SECRET_MARK}}
            ),
            'messenger_bot': types.SimpleNamespace(
                split_credentials=credentials, registered=lambda: {}
            ),
            'messenger_setup': types.SimpleNamespace(
                run_checks=run_checks, repair=repair_page, inbound_check=inbound_check
            ),
        }
        client = FakeHttpClient(status)
        with patch.dict(sys.modules, stand_ins):
            with patch.object(httpx, 'AsyncClient', lambda **kwargs: client):
                report = json.loads(asyncio.run(health._run({}, repair)))
        self.assertNotIn(SECRET_MARK, json.dumps(report))
        self.assertEqual(checked, [LIVE_CALLBACK, LIVE_CALLBACK])
        self.assertEqual(
            len(client.calls), 1, 'Shared app callback should be probed once per check'
        )
        # each Page gets the real-delivery row too; only a repair files what was missed
        self.assertEqual(self.inbound_calls, [('a', repair), ('b', repair)])
        return report, saved, repaired

    def test_check_only_flags_stale_callback_and_changes_nothing(self):
        report, saved, repaired = self.run_plugin()
        self.assertTrue(all(page['ok'] is False for page in report['pages']))
        self.assertEqual(saved, [])
        self.assertEqual(repaired, [])

    def test_repair_moves_only_the_callback_and_keeps_extension(self):
        report, saved, repaired = self.run_plugin(repair=True)
        self.assertTrue(all(page['ok'] is True for page in report['pages']))
        self.assertEqual(repaired, [LIVE_CALLBACK, LIVE_CALLBACK])
        expected = [(account_id, {'meta': {'webhook_url': LIVE_CALLBACK}}) for account_id in 'ab']
        self.assertEqual(saved, expected)

    def test_unreachable_callback_is_not_saved_as_fixed(self):
        report, saved, _ = self.run_plugin(repair=True, status=530)
        self.assertTrue(all(page['ok'] is False for page in report['pages']))
        self.assertEqual(saved, [])

    def test_failed_save_shows_up_in_the_report(self):
        report, _, _ = self.run_plugin(repair=True, save_ok=False)
        self.assertTrue(
            all(page['ok'] is False and page['repair_errors'] for page in report['pages'])
        )


if __name__ == '__main__':
    unittest.main(verbosity=2)
