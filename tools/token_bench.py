"""Measure the characters one chat turn sends to the model, with and without the token savings.

Usage:

    python tools/token_bench.py                 # every section
    python tools/token_bench.py --only loop     # only the scripted tool loops (needs no local data)
    python tools/token_bench.py --json out.json # also save the figures as JSON
    python tools/token_bench.py --state-dir <state folder> --brains <brains folder>

Asked for by the owner on 17/11/2026: cut tokens without making answers worse, and prove it with
before/after figures. The report has three sections.

  loop     Scripted tool sequences driven through the real engine loop (engine.openai_chat_with_mcp)
           against a stand-in model served on localhost. Each runs twice: savings off, then on. No key,
           no network, same result every run. The figure is the total size of every request body the
           model got during the turn, because each round resends the whole conversation and input
           tokens track that. One sequence changes its data between two identical calls; it must show
           zero references, proving a stale result is never handed back.
  machine  Read-only figures from this machine's logs, for week-on-week comparison: input tokens per
           turn grouped by provider (runtime.db) and what the tool result meter kept out of the
           conversation (tool_result_sizes.jsonl). Nothing gets written.
  skills   Sizes of the installed skills and how many exceed the 12,000-character cap of on-demand
           skill loading (those are loaded whole through the full skill list instead).

Answer quality is checked separately by tools/quality_eval.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / 'server'
# Same number as the max_body_chars default in lazy_skill_runtime.
SKILL_ON_DEMAND_LIMIT = 12_000

SKIPPED_DIRS = frozenset({'.git', 'node_modules', 'third_party', '.venv'})
SAVING_SWITCHES = ('NAOTA_RESULT_REPEAT_REFS', 'NAOTA_TOOL_RESULT_SHAPING')


# Section 1: scripted tool loops

REPORT_DOC = 'Weekly sales report\n' + ''.join(
    f'Order {n:04d}: 2 items, 245.000 VND, shipped\n' for n in range(150)
)
SUPPLIER_DOC = 'Supplier notes\n' + ''.join(
    f'Supplier {n:03d}: pays in 30 days, contact by phone\n' for n in range(90)
)
PLUGIN_ORDERS = {
    'orders': [
        {
            'id': 1000 + n,
            'customer': 'Nguyễn Thị Hồng',
            'note': 'giao buổi chiều',
            'total': 245000 + 1000 * n,
            'items': [{'sku': 'NM-500', 'qty': 2}],
        }
        for n in range(40)
    ]
}


def _read(path: str) -> tuple[str, dict]:
    return ('read_doc', {'path': path})


SCENARIOS = (
    {
        'name': 'reread',
        'what': 'reads report A, then notes B, then report A again, then answers',
        'calls': [_read('a.md'), _read('b.md'), _read('a.md')],
    },
    {
        'name': 'reread_twice',
        'what': 'reads report A three times while working through notes B',
        'calls': [_read('a.md'), _read('b.md'), _read('a.md'), _read('b.md'), _read('a.md')],
    },
    {
        'name': 'changed_data',
        'what': 'lists orders, creates one, lists again (the list changed: nothing may be reused)',
        'calls': [('list_orders', {}), ('create_order', {'sku': 'NM-500'}), ('list_orders', {})],
    },
    {
        'name': 'plugin_json',
        'what': 'a plugin returns 40 orders as indented, escaped JSON, then two more steps',
        'calls': [('plugin_orders', {}), _read('b.md'), _read('a.md')],
    },
)


class _FakeModel(BaseHTTPRequestHandler):
    """Replays queued chat completion replies and records the size of each request body."""

    replies: list = []
    body_sizes: list = []
    last_body: str = ''

    def log_message(self, *_args):
        return

    def do_POST(self):
        length = int(self.headers['Content-Length'])
        body = self.rfile.read(length).decode('utf-8')
        cls = type(self)
        cls.body_sizes.append(len(body))
        cls.last_body = body
        payload = json.dumps(cls.replies.pop(0), ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _tool_call_reply(index: int, tool: str, args: dict) -> dict:
    call = {
        'id': f'c{index}',
        'type': 'function',
        'function': {'name': tool, 'arguments': json.dumps(args)},
    }
    message = {'role': 'assistant', 'content': '', 'tool_calls': [call]}
    return {'choices': [{'message': message}]}


def _script_replies(calls) -> list[dict]:
    """One reply per tool call, then a closing text answer that carries usage."""
    replies = [_tool_call_reply(index, tool, args) for index, (tool, args) in enumerate(calls)]
    replies.append(
        {
            'choices': [{'message': {'role': 'assistant', 'content': 'Done.'}}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
        }
    )
    return replies


def _set_savings(enabled: bool, shaper) -> None:
    for switch in SAVING_SWITCHES:
        if enabled:
            os.environ.pop(switch)
        else:
            os.environ[switch] = '0'
    # The shaper caches its switch for a few seconds, so make it look again.
    shaper.settings(force=True)


def _percent_saved(before: int, after: int) -> float:
    if not before:
        return 0.0
    return round((before - after) * 100 / before, 1)


def _run_loop_scenarios() -> list[dict]:
    os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-token-bench-')
    os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
    os.environ.pop('NAOTA_TOOL_RESULT_SHAPING', None)
    sys.path.insert(0, str(SERVER))
    import engine  # noqa: E402
    import tool_result_reuse  # noqa: E402
    import tool_result_shaper  # noqa: E402

    server = ThreadingHTTPServer(('127.0.0.1', 0), _FakeModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    engine.OPENAI_URL = f'http://127.0.0.1:{port}/v1/chat/completions'

    store = {'orders': 3}

    async def read_doc(arguments):
        if arguments.get('path') == 'a.md':
            return REPORT_DOC
        return SUPPLIER_DOC

    async def list_orders(_args):
        listing = [{'id': n, 'status': 'new'} for n in range(store['orders'])] * 20
        return json.dumps({'orders': listing}, ensure_ascii=False)

    async def create_order(_args):
        store['orders'] += 1
        return '{"ok":true}'

    async def plugin_orders(_args):
        # Hand-written plugins tend to return indented JSON like this.
        return json.dumps(PLUGIN_ORDERS, indent=2)

    handlers = {
        'read_doc': read_doc,
        'list_orders': list_orders,
        'create_order': create_order,
        'plugin_orders': plugin_orders,
    }
    route = {name: {'call': handler} for name, handler in handlers.items()}
    tools = []
    for name in route:
        tools.append(
            {
                'fn': name,
                'server': 'bench',
                'name': name,
                'description': name,
                'schema': {'type': 'object', 'properties': {}},
            }
        )
    conversation = [
        {'role': 'system', 'content': 'You are a test assistant.'},
        {'role': 'user', 'content': 'Tổng hợp giúp tôi.'},
    ]

    def count_references(body: str) -> int:
        marker = tool_result_reuse.REFERENCE_MARK
        total = 0
        for message in json.loads(body)['messages']:
            if message.get('role') != 'tool':
                continue
            if str(message.get('content') or '').startswith(marker):
                total += 1
        return total

    async def run_turn(calls) -> tuple[int, int]:
        """Total request characters of the turn, and how many repeats came back as a reference."""
        _FakeModel.replies = _script_replies(calls)
        _FakeModel.body_sizes = []
        store['orders'] = 3
        async for _event in engine.openai_chat_with_mcp(
            'k', 'bench', conversation, 'off', tools, route
        ):
            pass
        return sum(_FakeModel.body_sizes), count_references(_FakeModel.last_body)

    results = []
    for scenario in SCENARIOS:
        calls = scenario['calls']
        _set_savings(False, tool_result_shaper)
        chars_off, _unused = asyncio.run(run_turn(calls))
        _set_savings(True, tool_result_shaper)
        chars_on, references = asyncio.run(run_turn(calls))
        results.append(
            {
                'scenario': scenario['name'],
                'what': scenario['what'],
                'rounds': len(calls) + 1,
                'chars_before': chars_off,
                'chars_after': chars_on,
                'references': references,
                'saved_pct': _percent_saved(chars_off, chars_on),
            }
        )
    server.shutdown()
    return results


# Section 2: read-only figures from this machine


def _percentile_90(values: list[int]) -> int:
    ordered = sorted(values)
    position = int(len(ordered) * 0.9) - 1 if len(ordered) > 1 else 0
    return int(ordered[position])


def _turn_stats(db_path: Path, cutoff: float) -> dict:
    """Input/output tokens per provider for measured turns since cutoff."""
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    query = (
        'SELECT provider, actual_input_tokens AS tin, actual_output_tokens AS tout, '
        'estimated_input_tokens AS est FROM runtime_steps '
        'WHERE started_at >= ? AND actual_input_tokens > 0'
    )
    records = conn.execute(query, (cutoff,)).fetchall()
    conn.close()
    grouped: dict = {}
    for record in records:
        grouped.setdefault(record['provider'] or '?', []).append(record)
    stats = {}
    for provider in sorted(grouped):
        group = grouped[provider]
        inputs = [record['tin'] for record in group]
        stats[provider] = {
            'turns': len(group),
            'median_input_tokens': int(statistics.median(inputs)),
            'p90_input_tokens': _percentile_90(inputs),
            'total_input_tokens': sum(inputs),
            'median_output_tokens': int(statistics.median(record['tout'] or 0 for record in group)),
        }
    return stats


def _meter_entries(state_dir: Path):
    """Parsed lines of the tool result meter log, the rotated file first."""
    for name in ('tool_result_sizes.jsonl.1', 'tool_result_sizes.jsonl'):
        log_path = state_dir / name
        if not log_path.is_file():
            continue
        with log_path.open('r', encoding='utf-8', errors='replace') as handle:
            for line in handle:
                try:
                    yield json.loads(line)
                except ValueError:
                    pass


def _tool_result_stats(state_dir: Path, since: str) -> dict:
    """Totals per result shape for meter entries newer than since."""
    by_shape: dict = {}
    for entry in _meter_entries(state_dir):
        if str(entry.get('ts') or '') < since:
            continue
        shape = str(entry.get('shape') or '?')
        bucket = by_shape.get(shape)
        if bucket is None:
            bucket = by_shape[shape] = {'calls': 0, 'raw_chars': 0, 'sent_chars': 0}
        bucket['calls'] += 1
        bucket['raw_chars'] += int(entry.get('raw_chars') or 0)
        bucket['sent_chars'] += int(entry.get('sent_chars') or 0)
    return by_shape


def _machine_figures(state_dir: Path, days: int) -> dict:
    report: dict = {'state_dir': str(state_dir), 'days': days}
    cutoff = time.time() - 86400 * days
    db_path = state_dir / 'runtime.db'
    if not db_path.is_file():
        report['turns_error'] = 'runtime.db not found'
    else:
        try:
            report['turns'] = _turn_stats(db_path, cutoff)
        except sqlite3.Error as exc:
            report['turns_error'] = str(exc)
    since = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(cutoff))
    report['tool_results'] = _tool_result_stats(state_dir, since)
    return report


# Section 3: installed skills


def _skill_files(roots: list[Path]):
    for base in roots:
        if base.is_dir():
            for skill_file in base.rglob('SKILL.md'):
                if not SKIPPED_DIRS.intersection(skill_file.parts):
                    yield skill_file


def _skill_sizes(roots: list[Path]) -> list[tuple[int, str]]:
    found = []
    for skill_file in _skill_files(roots):
        try:
            text = skill_file.read_text(encoding='utf-8', errors='replace')
        except OSError:
            text = None
        if text is not None:
            found.append((len(text), str(skill_file)))
    found.sort(reverse=True)
    return found


def _skill_report(roots: list[Path]) -> dict:
    sizes = _skill_sizes(roots)
    median = int(statistics.median(size for size, _path in sizes)) if sizes else 0
    return {
        'skills': len(sizes),
        'median_chars': median,
        'over_limit': sum(1 for size, _path in sizes if size > SKILL_ON_DEMAND_LIMIT),
        'limit': SKILL_ON_DEMAND_LIMIT,
        'largest': [{'chars': size, 'path': path} for size, path in sizes[:8]],
    }


# Printing


def _thousands(number: int) -> str:
    return f'{int(number):,}'


def _print_machine(machine: dict, days: int) -> None:
    print(f'\n== This machine, last {days} days ({machine["state_dir"]}) ==')
    turns = machine.get('turns')
    if turns:
        print(f'{"provider":<16}{"turns":>7}{"median in":>12}{"p90 in":>12}{"total in":>14}')
        for provider, row in turns.items():
            median_in = _thousands(row['median_input_tokens'])
            p90_in = _thousands(row['p90_input_tokens'])
            total_in = _thousands(row['total_input_tokens'])
            print(f'{provider:<16}{row["turns"]:>7}{median_in:>12}{p90_in:>12}{total_in:>14}')
    else:
        print('turns: ' + str(machine.get('turns_error') or 'none in this period'))
    shapes = machine['tool_results']
    if not shapes:
        print('tool results: none logged in this period')
        return
    print(f'{"tool results":<16}{"calls":>7}{"raw chars":>14}{"sent chars":>14}')
    for shape in sorted(shapes):
        row = shapes[shape]
        raw, sent = _thousands(row['raw_chars']), _thousands(row['sent_chars'])
        print(f'{shape:<16}{row["calls"]:>7}{raw:>14}{sent:>14}')


def _print_skills(skills: dict) -> None:
    print(f'\n== Skills ({skills["skills"]} found) ==')
    median, limit = _thousands(skills['median_chars']), _thousands(skills['limit'])
    print(f'median {median} chars; over the {limit}-char on-demand limit: {skills["over_limit"]}')
    for entry in skills['largest']:
        print(f'  {_thousands(entry["chars"]):>8}  {entry["path"]}')


def _print_loop(results: list[dict]) -> None:
    print('\n== Tool loop scenarios: characters sent to the model in one turn ==')
    header = f'{"scenario":<14}{"rounds":>7}{"before":>11}{"after":>11}{"saved":>8}{"refs":>6}'
    print(header + '  what')
    for row in results:
        before, after = _thousands(row['chars_before']), _thousands(row['chars_after'])
        print(
            f'{row["scenario"]:<14}{row["rounds"]:>7}{before:>11}{after:>11}'
            f'{row["saved_pct"]:>7}%{row["references"]:>6}  {row["what"]}'
        )
    print(
        "refs = repeats handed over as a one-line reference. 'changed_data' must show 0: its "
        'second list differs, so it goes out whole; what it saves there is compact JSON only.'
    )


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--only', choices=('loop', 'machine', 'skills'), default='')
    parser.add_argument('--state-dir', default=os.getenv('NAOTA_STATE_DIR') or str(SERVER))
    parser.add_argument('--brains', default=os.getenv('BRAINS_DIR') or str(ROOT / 'brains'))
    parser.add_argument('--days', type=int, default=7)
    parser.add_argument('--json', default='')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    options = _parse_args(argv)
    # Capture this now: the loop section repoints NAOTA_STATE_DIR at a temporary folder.
    state_dir = Path(options.state_dir)
    wanted = options.only
    report: dict = {'when': time.strftime('%Y-%m-%d %H:%M')}

    if wanted in ('', 'machine'):
        report['machine'] = _machine_figures(state_dir, options.days)
        _print_machine(report['machine'], options.days)

    if wanted in ('', 'skills'):
        skill_roots = [ROOT / '.claude' / 'skills', Path(options.brains)]
        report['skills'] = _skill_report(skill_roots)
        _print_skills(report['skills'])

    if wanted in ('', 'loop'):
        report['loop'] = _run_loop_scenarios()
        _print_loop(report['loop'])

    if options.json:
        output = json.dumps(report, ensure_ascii=False, indent=2)
        Path(options.json).write_text(output, encoding='utf-8')
        print(f'\nwritten: {options.json}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
