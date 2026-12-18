"""A result_view trims what a tool returns, but never at the cost of permission checks, error
text, paging information or the source receipt."""

from _paths import SERVER  # noqa: F401  - puts server/ on sys.path
import asyncio
import json
import unittest

from tool_result_view import project_result


def _task_list(count):
    """A tool reply shaped like a real list API: success flag, request id and fat rows."""
    rows = [
        {'id': n, 'title': f'Task {n}', 'body': 'X' * 1000, 'url': f'https://example.test/{n}'}
        for n in range(count)
    ]
    return json.dumps({'successful': True, 'request_id': 'r1', 'data': rows})


class ResultViewTests(unittest.TestCase):
    def test_gateway_executes_guarded_route_once_before_projection(self):
        import mcp_hub

        seen_args = []

        async def guarded_reader(args):
            seen_args.append(args)
            return '{"success":true,"data":[{"id":1,"body":"large"},{"id":2}]}'

        allowed = {'source_read': {'call': guarded_reader}}
        _, routes = mcp_hub._lazy_tools_and_route([], [], [], allowed, 5)
        run_tool = routes['naota_run_tool']['call']

        trimmed = asyncio.run(
            run_tool(
                {
                    'name': 'source_read',
                    'args': {'owner': 'fixture'},
                    'result_view': {'pointer': '/data', 'limit': 1},
                }
            )
        )
        self.assertEqual(seen_args, [{'owner': 'fixture'}])
        self.assertEqual(json.loads(trimmed)['data'], [{'id': 1, 'body': 'large'}])

        # A tool outside the allowed set is refused, and asking for a view does not sneak it in.
        refused = asyncio.run(run_tool({'name': 'not_authorized', 'result_view': {'limit': 1}}))
        self.assertTrue(refused.startswith('ERROR:'))
        self.assertEqual(len(seen_args), 1)

    def test_large_list_has_explicit_page_fields_sources_and_receipt(self):
        full = _task_list(500)
        view = {'pointer': '/data', 'fields': ['title'], 'limit': 3}
        projected = project_result(full, view, tool_name='read_tasks')
        parsed = json.loads(projected)

        self.assertLess(len(projected), len(full) // 20)
        self.assertEqual(parsed['result_view']['total_items'], 500)
        self.assertEqual(parsed['result_view']['next_offset'], 3)
        self.assertEqual(parsed['source_metadata'][0]['request_id'], 'r1')
        # id and url survive the field filter: they are what lets the model cite the row.
        self.assertEqual(
            parsed['data'][0], {'id': 0, 'title': 'Task 0', 'url': 'https://example.test/0'}
        )

        last_page = json.loads(
            project_result(full, {'pointer': '/data', 'offset': 499, 'limit': 3})
        )
        self.assertEqual(len(last_page['data']), 1)
        self.assertIsNone(last_page['result_view']['next_offset'])

    def test_errors_and_execution_failure_remain_verbatim(self):
        failing_replies = [
            'ERROR: denied',
            json.dumps({'successful': False, 'data': []}),
            json.dumps({'data': [{'error': 'partial failure'}]}),
            json.dumps({'data': {'status_code': 403}}),
        ]
        for reply in failing_replies:
            self.assertEqual(project_result(reply, {'pointer': '/data', 'limit': 1}), reply)

    def test_default_invalid_views_and_non_json_do_not_lose_data(self):
        small_reply = '{"data":[1,2,3]}'
        unusable_views = [
            None,
            {},
            {'pointer': '/missing'},
            {'limit': 0},
            {'limit': 300},
            {'fields': 'title'},
        ]
        for view in unusable_views:
            self.assertEqual(project_result(small_reply, view), small_reply)
        self.assertEqual(project_result('native text output', {'limit': 2}), 'native text output')

    def test_json_pointer_escaping_and_scalar_result(self):
        # ~1 stands for "/" and ~0 for "~" inside a JSON pointer.
        nested = '{"a/b":{"~key":42}}'
        self.assertEqual(json.loads(project_result(nested, {'pointer': '/a~1b/~0key'}))['data'], 42)


if __name__ == '__main__':
    unittest.main()
