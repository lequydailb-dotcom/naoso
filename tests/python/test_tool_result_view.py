"""Checks for result_view, the option that lets a model ask for a slice of a tool's JSON reply.

Trimming is welcome, but it must run after the normal permission check, and it must never
swallow an error, the paging numbers or the receipt that says where the rows came from.
"""

from _paths import SERVER  # noqa: F401  - puts server/ on sys.path
import asyncio
import json
import unittest

from tool_result_view import project_result


def _list_reply(row_count):
    """Build a reply like a real list endpoint: a success flag, a request id and heavy rows."""
    rows = []
    for index in range(row_count):
        rows.append(
            {
                'id': index,
                'title': f'Task {index}',
                'body': 'X' * 1000,
                'url': f'https://example.test/{index}',
            }
        )
    return json.dumps({'successful': True, 'request_id': 'r1', 'data': rows})


def _first_page(reply):
    return project_result(reply, {'pointer': '/data', 'limit': 1})


class ProjectResultTests(unittest.TestCase):
    def test_view_runs_after_the_permission_gate_and_only_once(self):
        import mcp_hub

        calls = []
        reader_reply = '{"success":true,"data":[{"id":1,"body":"large"},{"id":2}]}'

        async def reader(args):
            calls.append(args)
            return reader_reply

        _, route_table = mcp_hub._lazy_tools_and_route(
            [], [], [], {'source_read': {'call': reader}}, 5
        )
        gateway = route_table['naota_run_tool']['call']

        request = {
            'name': 'source_read',
            'args': {'owner': 'fixture'},
            'result_view': {'pointer': '/data', 'limit': 1},
        }
        sliced = asyncio.run(gateway(request))
        self.assertEqual(calls, [{'owner': 'fixture'}])
        self.assertEqual(json.loads(sliced)['data'], [{'id': 1, 'body': 'large'}])

        # Asking for a view of a tool the model may not call still gets a refusal, and the
        # permitted reader is not called a second time behind the scenes.
        denied = asyncio.run(gateway({'name': 'not_authorized', 'result_view': {'limit': 1}}))
        self.assertTrue(denied.startswith('ERROR:'))
        self.assertEqual(len(calls), 1)

    def test_big_list_is_paged_filtered_and_keeps_its_receipt(self):
        reply = _list_reply(500)
        page = project_result(
            reply, {'pointer': '/data', 'fields': ['title'], 'limit': 3}, tool_name='read_tasks'
        )
        body = json.loads(page)

        self.assertLess(len(page), len(reply) // 20)
        self.assertEqual(body['result_view']['total_items'], 500)
        self.assertEqual(body['result_view']['next_offset'], 3)
        self.assertEqual(body['source_metadata'][0]['request_id'], 'r1')
        # The field filter asked for title only, yet id and url stay so the row can be cited.
        expected_row = {'id': 0, 'title': 'Task 0', 'url': 'https://example.test/0'}
        self.assertEqual(body['data'][0], expected_row)

        tail = json.loads(project_result(reply, {'pointer': '/data', 'offset': 499, 'limit': 3}))
        self.assertEqual(len(tail['data']), 1)
        self.assertIsNone(tail['result_view']['next_offset'])

    def test_any_failure_comes_back_untouched(self):
        partial = {'data': [{'error': 'partial failure'}]}
        for reply in (
            'ERROR: denied',
            json.dumps({'successful': False, 'data': []}),
            json.dumps(partial),
            json.dumps({'data': {'status_code': 403}}),
        ):
            self.assertEqual(_first_page(reply), reply)

    def test_views_that_cannot_apply_return_the_reply_as_is(self):
        reply = '{"data":[1,2,3]}'
        unusable = (
            None,
            {},
            {'pointer': '/missing'},
            {'limit': 0},
            {'limit': 300},
            {'fields': 'title'},
        )
        for view in unusable:
            self.assertEqual(project_result(reply, view), reply)
        plain_text = 'native text output'
        self.assertEqual(project_result(plain_text, {'limit': 2}), plain_text)

    def test_pointer_unescapes_slash_and_tilde_and_returns_a_scalar(self):
        # In a JSON pointer "~1" means "/" and "~0" means "~".
        reply = '{"a/b":{"~key":42}}'
        self.assertEqual(json.loads(project_result(reply, {'pointer': '/a~1b/~0key'}))['data'], 42)


if __name__ == '__main__':
    unittest.main()
