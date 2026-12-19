"""Personal Zalo looks up names for unnamed chats on its own, without waiting for a new message."""

from _paths import SERVER  # noqa: F401
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

state_dir = TemporaryDirectory(prefix='naota-zalo-missing-names-')
os.environ['NAOTA_STATE_DIR'] = state_dir.name

import conversation_actions  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zalo  # noqa: E402


def open_chat(account, uid, title='', chat_type='private', sender_type='human', sender_id=''):
    """Store one 'Hello' in a chat and return the conversation id."""
    event = {
        'channel': 'zalo_personal',
        'account_id': account,
        'external_chat_id': uid,
        'chat_type': chat_type,
        'chat_title': title,
        'sender_type': sender_type,
        'sender_id': sender_id,
        'text': 'Hello',
    }
    return conversations.ghi_su_kien(event)['conversation_id']


def title_of(conversation_id):
    return conversations.chi_tiet(conversation_id)['title']


class FillMissingNames(unittest.IsolatedAsyncioTestCase):
    async def idle_pass(self, account, settings, now):
        await zalo._idle_turn(account, settings, now)
        await settings['missing_name_task']

    async def test_only_blank_private_chats_of_the_idle_account_are_named(self):
        unnamed = open_chat('first', '10101')
        renamed = open_chat('first', '10102')
        conversations.rename_conversation(renamed, 'Tên chị đặt')
        group = open_chat(
            'first', '10103', chat_type='group', sender_type='customer', sender_id='10104'
        )
        group_title_before = title_of(group)
        same_uid_other_account = open_chat('second', '10101')
        self.assertIsNone(conversations.chi_tiet(unnamed)['customer_id'])

        with patch.object(conversation_actions, 'profile', new_callable=AsyncMock) as lookup:
            lookup.return_value = {'ok': True, 'name': 'Dương'}
            await self.idle_pass({'id': 'first'}, {'alias_due': 5000}, 100)

        lookup.assert_awaited_once_with(
            {
                'channel': 'zalo_personal',
                'channel_account_id': 'zalo_personal:first',
                'external_chat_id': '10101',
                'chat_type': 'private',
            }
        )
        self.assertEqual(title_of(unnamed), 'Dương')
        self.assertEqual(title_of(renamed), 'Tên chị đặt')
        self.assertEqual(title_of(group), group_title_before)
        self.assertEqual(title_of(same_uid_other_account), '10101')

    async def test_a_useless_answer_keeps_the_id_and_waits_before_asking_again(self):
        account = {'id': 'retry'}
        unnamed = open_chat('retry', '20201')
        settings = {'alias_due': 5000}
        answers = [{'ok': True, 'name': '20201'}, {'ok': True, 'name': 'Chị Vy'}]
        with patch.object(conversation_actions, 'profile', new_callable=AsyncMock) as lookup:
            lookup.side_effect = answers
            await self.idle_pass(account, settings, 100)
            self.assertEqual(title_of(unnamed), '20201')

            await self.idle_pass(account, settings, 400)
            self.assertEqual(lookup.await_count, 1)

            await self.idle_pass(account, settings, 2000)
            self.assertEqual(lookup.await_count, 2)
        self.assertEqual(title_of(unnamed), 'Chị Vy')


if __name__ == '__main__':
    unittest.main()
