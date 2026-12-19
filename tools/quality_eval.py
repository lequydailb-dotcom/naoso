"""Quality eval: do Naota's answers stay as good after a token saving? (2026-11-17)

Usage:

    python tools/quality_eval.py run                  # the sample set, Naota CLI profile
    python tools/quality_eval.py run --set my_set.json --repeat 2 --out before.json
    python tools/quality_eval.py compare before.json after.json   # exits 1 if a task regressed

Why it exists: the owner asked on 17/11/2026 for savings that leave results untouched ("anh cần
vừa tiết kiệm và vừa không ảnh hưởng đến chất lượng kết quả"). Token use is measured elsewhere;
this tool measures answer quality. Every task of a set goes to a RUNNING Naota over the /chat
endpoint the CLI also uses (the token comes from `naota login`, or from NAOTA_URL plus
NAOTA_TOKEN), each in its own fresh session. For every answer it keeps:

  - the text, plus the share of the task's key facts it mentions. Each `must` entry lists the
    spellings that count, compared without accents or case (key-fact coverage in the style of
    Graphify);
  - any forbidden string it contains (`must_not`, such as the em dash the owner banned);
  - the seconds taken and, when Naota runs on this same machine, the tokens of the turn, taken
    from the lines added to usage-events.jsonl meanwhile. Background jobs that run at the same
    time are included, so measure on an idle machine.

Run the set once before a change and once after it (or with a saving off, then on, e.g.
NAOTA_RESULT_REPEAT_REFS=0 and a restart), then call `compare`. It prints, per task, the token
change and the coverage change, and flags WORSE when coverage fell or a banned string showed up.
Models vary from run to run, so --repeat 2 or 3 smooths that out. The answers of both runs are
also written side by side to a .txt beside the second file, easy to read on a phone.

tools/eval/sample_set.json only carries generic tasks. The useful tasks are the owner's own:
copy that file and fill it with real questions and the facts a good answer has to include.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SET = ROOT / 'tools' / 'eval' / 'sample_set.json'

_LOCAL_HOSTS = ('127.0.0.1', 'localhost', '::1')


def fold(text: str) -> str:
    """Accent-free lowercase, so "Đơn hàng" matches "don hang"."""
    plain = str(text or '').replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFD', plain)
    kept = (char for char in decomposed if unicodedata.category(char) != 'Mn')
    return ''.join(kept).lower()


def score(answer: str, must: list, must_not: list) -> dict:
    """Coverage of the key facts, the facts missed, and the banned strings present."""
    haystack = fold(answer)
    facts = must or []
    missing = []
    for fact in facts:
        spellings = fact if isinstance(fact, list) else [fact]
        if not any(fold(spelling) in haystack for spelling in spellings):
            missing.append(spellings[0])
    found = [banned for banned in (must_not or []) if banned and banned in answer]
    coverage = round((len(facts) - len(missing)) / len(facts), 3) if facts else 1.0
    return {'coverage': coverage, 'missing': missing, 'violations': found}


def _cli_profile() -> dict:
    """The Naota CLI profile picked by NAOTA_PROFILE or the config's default."""
    try:
        config = json.loads((Path.home() / '.naota' / 'config.json').read_text(encoding='utf-8'))
        name = os.getenv('NAOTA_PROFILE') or config.get('default') or ''
        return (config.get('profiles') or {}).get(name) or {}
    except (OSError, ValueError):
        return {}


def profile(url: str, token: str) -> tuple[str, str]:
    """Pick URL and token from the flags, then NAOTA_URL/NAOTA_TOKEN, then the CLI profile."""
    if not (url and token):
        saved = _cli_profile()
        url = url or os.getenv('NAOTA_URL') or saved.get('url') or ''
        token = token or os.getenv('NAOTA_TOKEN') or saved.get('token') or ''
    return url.rstrip('/'), token


class UsageWindow:
    """Sum the tokens appended to usage-events.jsonl from start() to stop().

    Only possible when Naota runs on this machine; otherwise there is no file to read.
    """

    def __init__(self, state_dir: Path | None):
        self.path = state_dir / 'usage-events.jsonl' if state_dir else None
        self.offset = 0

    def _exists(self) -> bool:
        return bool(self.path) and self.path.is_file()

    def start(self) -> None:
        try:
            self.offset = self.path.stat().st_size if self._exists() else 0
        except OSError:
            self.offset = 0

    def stop(self) -> tuple[int | None, int | None]:
        if not self._exists():
            return None, None
        total_in = total_out = 0
        try:
            with self.path.open('rb') as handle:
                handle.seek(self.offset)
                appended = handle.read().decode('utf-8', 'replace')
        except OSError:
            return None, None
        for line in appended.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            total_in += int(event.get('in') or 0)
            total_out += int(event.get('out') or 0)
        return total_in, total_out


def _state_dir(args, url: str) -> Path | None:
    if args.state_dir:
        return Path(args.state_dir)
    if (urlparse(url).hostname or '') not in _LOCAL_HOSTS:
        return None
    return Path(os.getenv('NAOTA_STATE_DIR') or ROOT / 'server')


def _ask(client, httpx, url: str, headers: dict, form: dict) -> dict:
    """POST one question; a failure becomes a not-ok body carrying the reason."""
    try:
        response = client.post(url + '/chat', headers=headers, data=form)
        if response.status_code != 200:
            return {'ok': False, 'text': f'HTTP {response.status_code}'}
        return response.json()
    except (httpx.HTTPError, ValueError) as error:
        return {'ok': False, 'text': f'{type(error).__name__}: {error}'}


def _mean(tries: list, key: str):
    known = [attempt[key] for attempt in tries if attempt[key] is not None]
    return round(statistics.mean(known), 3) if known else None


def _summarize(task: dict, tries: list) -> dict:
    return {
        'id': task['id'],
        'ask': task['ask'],
        'tries': tries,
        'coverage': _mean(tries, 'coverage'),
        'tokens_in': _mean(tries, 'tokens_in'),
        'tokens_out': _mean(tries, 'tokens_out'),
        'seconds': _mean(tries, 'seconds'),
        'violations': sorted({banned for attempt in tries for banned in attempt['violations']}),
        'failed': sum(1 for attempt in tries if not attempt['ok']),
    }


def _report_line(row: dict) -> str:
    tokens = '' if row['tokens_in'] is None else f"  in {int(row['tokens_in']):,} tok"
    banned = f"  BANNED {row['violations']}" if row['violations'] else ''
    failed = f"  {row['failed']} failed" if row['failed'] else ''
    return f"  {row['id']:<22} coverage {row['coverage']:.2f}{tokens}  {row['seconds']}s" + (
        banned + failed
    )


def run(a) -> int:
    # httpx lives in Naota's own venv; importing it here keeps `compare` usable anywhere.
    import httpx

    url, token = profile(a.url, a.token)
    if not url:
        print(
            'No Naota to ask: run `naota login <url>` first, or pass --url and --token.',
            file=sys.stderr,
        )
        return 2
    spec = json.loads(Path(a.set).read_text(encoding='utf-8'))
    wanted = a.only.split(',') if a.only else None
    tasks = [task for task in spec.get('tasks') or [] if wanted is None or task.get('id') in wanted]
    window = UsageWindow(_state_dir(a, url))
    run_id = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:4]
    headers = {'User-Agent': 'naota-quality-eval'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    unknown = '' if window.path else ' (tokens unknown: Naota is not on this machine)'
    print(f'run {run_id}: {len(tasks)} tasks x {a.repeat} on {url}' + unknown)
    results = []
    with httpx.Client(timeout=a.timeout) as client:
        for task in tasks:
            tries = []
            for attempt in range(a.repeat):
                form = {
                    'message': task['ask'],
                    'brain': a.brain,
                    'session': f"eval-{run_id}-{task['id']}-{attempt}",
                    'host': 'quality-eval',
                }
                window.start()
                began = time.time()
                body = _ask(client, httpx, url, headers, form)
                seconds = round(time.time() - began, 1)
                tokens_in, tokens_out = window.stop()
                answer = str(body.get('text') or '')
                tries.append(
                    {
                        'ok': bool(body.get('ok', False)),
                        'seconds': seconds,
                        'tokens_in': tokens_in,
                        'tokens_out': tokens_out,
                        'answer': answer,
                        **score(answer, task.get('must'), task.get('must_not')),
                    }
                )
            row = _summarize(task, tries)
            results.append(row)
            print(_report_line(row))
    out = Path(a.out or f'quality-{run_id}.json')
    document = {'run': run_id, 'url': url, 'set': str(a.set), 'repeat': a.repeat, 'tasks': results}
    out.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'written: {out}')
    return 0


def _load_run(path) -> dict:
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _regressed(earlier: dict, later: dict) -> bool:
    """Coverage fell, or a banned string appeared that the earlier run did not have."""
    if later['coverage'] < earlier['coverage'] - 1e-9:
        return True
    return bool(set(later['violations']) - set(earlier['violations']))


def _side_by_side(task: dict, earlier: dict, verdict: str) -> str:
    return (
        f"### {task['id']}  ({verdict})\n{task['ask']}\n\n--- before ---\n"
        f"{earlier['tries'][0]['answer']}\n\n--- after ---\n{task['tries'][0]['answer']}\n"
    )


def compare(a) -> int:
    earlier_run = _load_run(a.before)
    later_run = _load_run(a.after)
    by_id = {task['id']: task for task in earlier_run['tasks']}
    regressions = 0
    sections = []
    tokens_before = tokens_after = 0
    print(f"{'task':<22}{'coverage':>17}{'tokens in':>24}  verdict")
    for task in later_run['tasks']:
        earlier = by_id.get(task['id'])
        if not earlier:
            continue
        coverage = f"{earlier['coverage']:.2f} -> {task['coverage']:.2f}"
        tokens = ''
        old_in, new_in = earlier.get('tokens_in'), task.get('tokens_in')
        if old_in is not None and new_in is not None:
            tokens_before += old_in
            tokens_after += new_in
            change = (new_in - old_in) * 100 / old_in if old_in else 0.0
            tokens = f'{int(old_in):,} -> {int(new_in):,} ({change:+.0f}%)'
        worse = _regressed(earlier, task)
        regressions += worse
        verdict = 'WORSE' if worse else 'ok'
        print(f"{task['id']:<22}{coverage:>17}{tokens:>24}  {verdict}")
        sections.append(_side_by_side(task, earlier, verdict))
    if tokens_before:
        percent = (tokens_after - tokens_before) * 100 / tokens_before
        print(
            f'\ntotal input tokens: {int(tokens_before):,} -> {int(tokens_after):,} '
            f'({percent:+.1f}%)'
        )
    print(f'tasks worse: {regressions}')
    side = Path(a.after).with_suffix('.compare.txt')
    side.write_text('\n'.join(sections), encoding='utf-8')
    print(f'answers side by side: {side}')
    return 1 if regressions else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest='cmd', required=True)
    asker = commands.add_parser('run', help='send every task of a set to a running Naota')
    asker.add_argument('--set', default=str(DEFAULT_SET))
    asker.add_argument('--only', default='', help='comma-separated task ids')
    asker.add_argument('--repeat', type=int, default=1)
    asker.add_argument('--brain', default=os.getenv('NAOTA_BRAIN', ''))
    asker.add_argument('--url', default='')
    asker.add_argument('--token', default='')
    asker.add_argument(
        '--state-dir', default='', help='Naota state folder, to read token usage (local Naota only)'
    )
    asker.add_argument('--timeout', type=float, default=900.0)
    asker.add_argument('--out', default='')
    judge = commands.add_parser('compare', help='compare two runs of the same set')
    judge.add_argument('before')
    judge.add_argument('after')
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    return run(args) if args.cmd == 'run' else compare(args)


if __name__ == '__main__':
    raise SystemExit(main())
