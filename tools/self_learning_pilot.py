"""Pilot run of the self-learning loop (server/improvement_loop.py) against a real model, on one shop skill.

The skill under test reconciles a shop's orders with its bank transfers. Every case is generated here with
its answer known by construction, so no real account or customer appears. The starting skill only knows the
output shape and the plain rule (same order code, same amount). The shop's own habits are left out on purpose:
the loop has to pick them up from tuning feedback, and the sealed qualification cases mix them in new ways.

  R1 memos write order codes loosely (dh-1023, "don 1023");
  R2 amounts show up as 1.250.000d, 1250k or 1,25tr;
  R3 COD payouts from carriers (GHTK, GHN, Viettel Post) lose a fee of at most 30.000 and still count as paid;
  R4 a single transfer can cover every order named in its memo if the amount is their total;
  R5 several transfers for the same order add up;
  R6 refunds (negative lines) do not count;
  R7 any other gap is an amount mismatch.

Model: the brain's chosen Claude Code CLI in print mode, customisations off (`--safe-mode`), no tools
(`--tools ""`), nothing saved between calls, a system prompt written for the pilot, run from an empty folder.
Nothing gets installed; the existing sign-in is reused.

Run it as:
    python tools/self_learning_pilot.py --out <dir> [--model M --effort E --k 1 --width 4] [--dry]
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'server'))
import improvement_loop as L  # noqa: E402

CARRIER_SENDERS = ('GHTK COD', 'GHN COD', 'Viettel Post COD')
CUSTOMER_NAMES = tuple('Lan Minh Hoa Tuan Mai Khang Thu Long Nga Phuc Vy Son Ha Quang'.split())
RESULT_FIELDS = ('da_khop', 'chua_thanh_toan', 'lech_tien', 'giao_dich_la')

BASE_SKILL = """# Doi soat don hang voi giao dich ngan hang

Muc tieu: cho danh sach don hang va danh sach giao dich ngan hang, xac dinh don nao da duoc thanh toan.

Cach lam:
1. Voi moi giao dich, tim ma don hang trong noi dung chuyen khoan.
2. Neu tim thay ma don va so tien bang so tien don: don do da khop.
3. Neu tim thay ma don nhung so tien khac: ghi vao lech tien.
4. Don khong co giao dich nao: chua thanh toan.
5. Giao dich khong khop don nao: giao dich la.

Tra ve DUY NHAT mot JSON:
{"da_khop": [ma don], "chua_thanh_toan": [ma don], "lech_tien": [{"ma": ma don, "can_thu": so, "da_nhan": so}], "giao_dich_la": [ma giao dich]}
So tien la so nguyen VND, khong dau cham.
"""


def _dotted(value: int) -> str:
    """1250000 -> '1.250.000' (Vietnamese thousands separator)."""
    return format(value, ',').replace(',', '.')


def _spell_amount(draws, value: int, loose: bool) -> str:
    """Write an amount the strict way, or (loose) as a shop owner might type it in a memo."""
    if loose:
        style = draws.choice(('dot_d', 'k', 'tr'))
        if style == 'k' and value % 1000 == 0:
            return str(value // 1000) + 'k'
        if style != 'dot_d' and value % 10000 == 0:
            millions = f'{value / 1_000_000:.2f}'.rstrip('0').rstrip('.')
            return millions.replace('.', ',') + 'tr'
        return _dotted(value) + 'd'
    return _dotted(value)


class CaseBuilder:
    """Assembles one reconciliation case and records the expected answer while doing so.

    The order of random draws is part of the pre-registered data: changing it would change every case.
    """

    def __init__(self, draws, fee_cycle=None):
        self.draws = draws
        self.fee_cycle = fee_cycle
        self.orders = []
        self.payments = []
        self.expected = {name: set() for name in RESULT_FIELDS}
        self.free_codes = draws.sample(range(1001, 9999), 12)

    def _name(self) -> str:
        return self.draws.choice(CUSTOMER_NAMES)

    def _new_order(self):
        code = 'DH' + str(self.free_codes.pop())
        amount = 1000 * self.draws.randrange(150, 3000)
        self.orders.append((code, self._name(), amount))
        return code, amount

    def _transfer(self, sender, memo, amount, loose=False):
        payment_id = 'GD' + format(len(self.payments) + 1, '02d')
        if amount < 0:
            written = '-' + _spell_amount(self.draws, -amount, False)
        else:
            written = _spell_amount(self.draws, amount, loose)
        self.payments.append((payment_id, sender, memo, written))
        return payment_id

    def _memo_for(self, code, loose=False):
        if loose:
            digits = code[2:]
            return self.draws.choice(
                (f'dh-{digits} thanh toan', f'tt don {digits}', f'Dh {digits} ck')
            )
        return f'{code} {self._name()} chuyen khoan'

    def _mismatch(self, code, due, received):
        self.expected['lech_tien'].add((code, due, received))

    # Twists. Each one adds rows plus their expected outcome.

    def add_plain(self, loose_code=False, loose_amount=False):
        code, amount = self._new_order()
        sender = self._name()
        self._transfer(sender, self._memo_for(code, loose_code), amount, loose_amount)
        self.expected['da_khop'].add(code)

    def add_loose_code(self):
        self.add_plain(loose_code=True)

    def add_loose_amount(self):
        self.add_plain(loose_amount=True)

    def add_cod_within_fee(self):
        code, amount = self._new_order()
        # Design 2 feeds tuning cases a rotating fee so the evidence reads "anything up to 30.000".
        if self.fee_cycle is None:
            fee = self.draws.choice((15000, 20000, 22000, 25000, 30000))
        else:
            fee = next(self.fee_cycle)
        self._transfer(self.draws.choice(CARRIER_SENDERS), 'COD ' + code, amount - fee)
        self.expected['da_khop'].add(code)

    def add_cod_fee_too_big(self):
        code, amount = self._new_order()
        received = amount - self.draws.choice((45000, 60000, 80000))
        self._transfer(self.draws.choice(CARRIER_SENDERS), 'COD ' + code, received)
        self._mismatch(code, amount, received)

    def add_combined(self):
        first_code, first_amount = self._new_order()
        second_code, second_amount = self._new_order()
        memo = f'{first_code} {second_code} gop'
        self._transfer(self._name(), memo, first_amount + second_amount)
        self.expected['da_khop'].update((first_code, second_code))

    def add_split(self):
        code, amount = self._new_order()
        deposit = 1000 * (amount // 2000)
        self._transfer(self._name(), code + ' lan 1', deposit)
        self._transfer(self._name(), code + ' lan 2', amount - deposit)
        self.expected['da_khop'].add(code)

    def add_split_short(self):
        code, amount = self._new_order()
        part = 1000 * (amount // 3000)
        self._transfer(self._name(), code + ' coc', part)
        self._transfer(self._name(), code + ' tra them', part)
        self._mismatch(code, amount, 2 * part)

    def add_refund(self):
        code, amount = self._new_order()
        self._transfer(self._name(), code + ' chuyen khoan', amount)
        refunded = 1000 * self.draws.randrange(50, 200)
        self._transfer('Shop', f'hoan tien {code} doi hang', -refunded)
        self.expected['da_khop'].add(code)

    def add_overpay(self):
        code, amount = self._new_order()
        received = amount + self.draws.choice((10000, 50000, 100000))
        self._transfer(self._name(), code + ' chuyen khoan', received)
        self._mismatch(code, amount, received)

    def add_unpaid(self):
        code = self._new_order()[0]
        self.expected['chua_thanh_toan'].add(code)

    def add_stray(self):
        sender = self._name()
        memo = self.draws.choice(('ung ho quy', 'chuyen tien', 'tra no cu'))
        payment_id = self._transfer(sender, memo, 1000 * self.draws.randrange(50, 900))
        self.expected['giao_dich_la'].add(payment_id)

    def finish(self):
        """Shuffle the rows and return (prompt text, expected JSON answer)."""
        self.draws.shuffle(self.orders)
        self.draws.shuffle(self.payments)
        text = ['Danh sach don hang:', '| Ma don | Khach | So tien |', '|---|---|---|']
        for code, customer, amount in self.orders:
            text.append(f'| {code} | {customer} | {_dotted(amount)} |')
        text.append('')
        text.append('Giao dich ngan hang:')
        text.append('| Ma GD | Nguoi chuyen | Noi dung | So tien |')
        text.append('|---|---|---|---|')
        for row in self.payments:
            text.append('| ' + ' | '.join(row) + ' |')
        text.append('')
        text.append('Hay doi soat va tra ve JSON dung dinh dang trong skill.')

        mismatches = [
            {'ma': code, 'can_thu': due, 'da_nhan': got}
            for code, due, got in self.expected['lech_tien']
        ]
        answer = {}
        for name in RESULT_FIELDS:
            if name == 'lech_tien':
                answer[name] = sorted(mismatches, key=lambda item: item['ma'])
            else:
                answer[name] = sorted(self.expected[name])
        return '\n'.join(text), answer


# Twist name (as used in case families) -> builder step.
TWISTS = {
    'plain': CaseBuilder.add_plain,
    'code_format': CaseBuilder.add_loose_code,
    'amount_format': CaseBuilder.add_loose_amount,
    'cod_fee': CaseBuilder.add_cod_within_fee,
    'cod_fee_too_big': CaseBuilder.add_cod_fee_too_big,
    'combined': CaseBuilder.add_combined,
    'split': CaseBuilder.add_split,
    'split_short': CaseBuilder.add_split_short,
    'refund': CaseBuilder.add_refund,
    'overpay': CaseBuilder.add_overpay,
    'unpaid': CaseBuilder.add_unpaid,
    'unknown': CaseBuilder.add_stray,
}


def _mixes(table: str) -> list:
    """One mix per line, twist names separated by spaces, applied left to right."""
    return [tuple(line.split()) for line in table.strip().splitlines()]


TUNING_MIXES = _mixes("""
cod_fee unpaid
combined amount_format
split unknown
refund overpay
code_format cod_fee_too_big
split_short plain
combined refund
cod_fee split
""")
SEALED_MIXES = _mixes("""
cod_fee combined
cod_fee refund
cod_fee overpay
combined split
combined unknown
refund split_short
code_format refund
amount_format split
cod_fee_too_big combined
split_short unknown
code_format overpay
amount_format cod_fee unpaid
combined refund split
cod_fee split_short
code_format combined overpay
amount_format refund unknown
""")

# Design 2 was registered after pilot 1 and before running it: a new seed, varied tuning fees, 24 sealed
# cases. The decision rule (sign test, p < 0.05) and k stay as they were.
TUNING_MIXES_V2 = _mixes("""
cod_fee unpaid
amount_format cod_fee
amount_format combined
split unknown
overpay refund
code_format cod_fee_too_big
plain split_short
combined refund
cod_fee split
overpay unknown
""")
SEALED_MIXES_V2 = SEALED_MIXES + _mixes("""
cod_fee code_format
cod_fee_too_big refund
overpay split
combined split_short
cod_fee unknown
amount_format overpay
code_format split
cod_fee_too_big split
""")


def make_cases(seed: int = 26102026, design: int = 1) -> list:
    draws = random.Random(seed)
    if design == 1:
        plan = (('tuning', TUNING_MIXES), ('qualification', SEALED_MIXES))
        fees = None
    else:
        plan = (('tuning', TUNING_MIXES_V2), ('qualification', SEALED_MIXES_V2))
        fees = itertools.cycle((15000, 22000, 30000, 18000, 25000)) if design == 2 else None
    cases = []
    for split, mixes in plan:
        for number, mix in enumerate(mixes, start=1):
            builder = CaseBuilder(draws, fees if split == 'tuning' else None)
            for twist in mix:
                TWISTS[twist](builder)
            # A row or two of ordinary payments so the twists are not alone.
            for _ in range(draws.choice((1, 2))):
                builder.add_plain()
            prompt, answer = builder.finish()
            case_id = split[0] + format(number, '02d')
            cases.append(L.Case(case_id, '+'.join(sorted(mix)), split, prompt, answer))
    return cases


def extract_json(text: str):
    """Pull the JSON object out of a model reply, fenced or not."""
    body = text.strip()
    if '```' in body:
        body = body.split('```')[1]
        if body.startswith('json'):
            body = body[4:]
    first = body.find('{')
    last = body.rfind('}')
    return json.loads(body[first : last + 1])


def _code_list(values) -> list:
    return sorted({str(value) for value in values or []})


def _normalise(reply: dict) -> dict:
    mismatches = []
    for item in reply.get('lech_tien') or []:
        mismatches.append(
            {
                'ma': str(item.get('ma')),
                'can_thu': int(item.get('can_thu')),
                'da_nhan': int(item.get('da_nhan')),
            }
        )
    mismatches.sort(key=lambda item: item['ma'])
    return {
        'da_khop': _code_list(reply.get('da_khop')),
        'chua_thanh_toan': _code_list(reply.get('chua_thanh_toan')),
        'lech_tien': mismatches,
        'giao_dich_la': _code_list(reply.get('giao_dich_la')),
    }


def grade(case, output) -> dict:
    try:
        got = _normalise(extract_json(output))
    except Exception as problem:  # noqa: BLE001
        reason = f'output is not the required JSON ({type(problem).__name__})'
        return {'pass': False, 'score': 0.0, 'feedback': reason}
    misses = []
    correct = 0
    for name, expected in case.answer.items():
        if got[name] == expected:
            correct += 1
        else:
            misses.append(f'{name}: expected {expected}, got {got[name]}')
    return {
        'pass': not misses,
        'score': correct / 4,
        'feedback': '; '.join(misses) if misses else 'all fields correct',
    }


SOLVER_PREFIX = 'Ban la tro ly Naota cua mot cua hang. Lam dung theo skill duoi day.\n\n<skill>\n'
SOLVER_SUFFIX = '\n</skill>\n\nChi tra ve JSON, khong giai thich.'
IMPROVER_SYSTEM = (
    'You improve skills for the Naota assistant. Write the skill in Vietnamese without '
    'diacritics, like the current one.'
)


class CliEngine:
    """Runs the selected Claude Code CLI once per call: print mode, no tools, no customisations,
    from a fresh empty folder."""

    def __init__(self, model: str, effort: str, timeout: int = 240) -> None:
        self.model = model
        self.effort = effort
        self.timeout = timeout
        self.cwd = Path(tempfile.mkdtemp(prefix='naota-pilot-'))
        self.usage = {'calls': 0, 'cost_usd': 0.0, 'models': set(), 'errors': 0}
        # shutil.which finds claude.exe or claude.cmd on Windows.
        self.binary = shutil.which('claude') or 'claude'
        self.lock = threading.Lock()  # guards self.usage

    def _argv(self, system: str) -> list:
        argv = [self.binary, '-p', '--safe-mode', '--tools', '', '--no-session-persistence']
        argv += ['--model', self.model, '--effort', self.effort]
        argv += ['--output-format', 'json', '--system-prompt', system]
        return argv

    def _tally(self, reply: dict) -> None:
        # Worker threads update the same counters, hence the lock.
        with self.lock:
            self.usage['calls'] += 1
            self.usage['cost_usd'] += float(reply.get('total_cost_usd') or 0)
            self.usage['models'].update((reply.get('modelUsage') or {}).keys())
            if reply.get('is_error'):
                self.usage['errors'] += 1

    def _call(self, system: str, prompt: str) -> str:
        finished = subprocess.run(
            self._argv(system),
            input=prompt,
            capture_output=True,
            text=True,
            encoding='utf-8',
            cwd=self.cwd,
            timeout=self.timeout,
        )
        reply = json.loads(finished.stdout)
        self._tally(reply)
        if reply.get('is_error'):
            raise RuntimeError(str(reply.get('result'))[:200])
        return str(reply.get('result') or '')

    def solve(self, skill_text: str, prompt: str) -> str:
        return self._call(SOLVER_PREFIX + skill_text + SOLVER_SUFFIX, prompt)

    def improve(self, request: str) -> str:
        return self._call(IMPROVER_SYSTEM, request)


def perfect_solver(case_by_prompt):
    """A stand-in solver that always answers right; used by --dry."""

    def answer(_skill, prompt):
        return json.dumps(case_by_prompt[prompt].answer, ensure_ascii=False)

    return answer


def _parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', required=True)
    parser.add_argument('--model', default='claude-opus-5-5')
    parser.add_argument('--effort', default='medium')
    parser.add_argument('--k', type=int, default=1)
    parser.add_argument('--width', type=int, default=4)
    parser.add_argument(
        '--dry', action='store_true', help='oracle solver, no model call (checks data and checker)'
    )
    parser.add_argument('--seed', type=int, default=26102026)
    parser.add_argument('--design', type=int, choices=(1, 2), default=1)
    return parser.parse_args()


def _dump_cases(folder: Path, cases: list) -> None:
    rows = []
    for case in cases:
        rows.append(
            {
                'id': case.id,
                'family': case.family,
                'split': case.split,
                'prompt': case.prompt,
                'answer': case.answer,
            }
        )
    text = json.dumps(rows, ensure_ascii=False, indent=1)
    (folder / 'cases.json').write_text(text, encoding='utf-8')


def _event_logger(folder: Path):
    log = (folder / 'events.jsonl').open('a', encoding='utf-8')

    def record(kind, data):
        entry = {'at': time.time(), 'kind': kind, **data}
        log.write(json.dumps(entry, ensure_ascii=False) + '\n')
        log.flush()
        print(kind, data, flush=True)  # live progress on the console

    return record


def _run_dry(cases, record, k):
    lookup = {case.prompt: case for case in cases}
    broken = [case.id for case in cases if not grade(case, json.dumps(case.answer))['pass']]
    print('checker self-test failures:', broken)
    loop = L.Loop(
        cases,
        solve=perfect_solver(lookup),
        improve=lambda text: 'no',
        check=grade,
        on_event=record,
    )
    return loop.run(BASE_SKILL, k=k), {'calls': 0}


def _run_live(cases, record, args):
    engine = CliEngine(model=args.model, effort=args.effort)
    loop = L.Loop(
        cases,
        solve=engine.solve,
        improve=engine.improve,
        check=grade,
        width=args.width,
        on_event=record,
    )
    began = time.time()
    outcome = loop.run(BASE_SKILL, k=args.k, qualification_repeats=2)
    spent = dict(engine.usage)
    spent['models'] = sorted(engine.usage['models'])
    spent['seconds'] = round(time.time() - began)
    return outcome, spent


def main() -> None:
    args = _parse_args()
    folder = Path(args.out)
    folder.mkdir(parents=True, exist_ok=True)
    cases = make_cases(args.seed, args.design)
    _dump_cases(folder, cases)
    record = _event_logger(folder)

    if args.dry is True:
        outcome, spent = _run_dry(cases, record, args.k)
    else:
        outcome, spent = _run_live(cases, record, args)

    for label, skill_text in outcome.versions.items():
        (folder / f'skill-{label}.md').write_text(skill_text, encoding='utf-8')
    sealed_rows = [json.dumps(row.__dict__, ensure_ascii=False) for row in outcome.qualification]
    (folder / 'qualification.jsonl').write_text('\n'.join(sealed_rows), encoding='utf-8')

    summary = outcome.to_dict()
    summary.update(
        usage=spent,
        model=args.model,
        effort=args.effort,
        k=args.k,
        seed=args.seed,
        design=args.design,
    )
    summary['cases'] = {
        'tuning': sum(case.split == 'tuning' for case in cases),
        'qualification': sum(case.split == 'qualification' for case in cases),
    }
    (folder / 'result.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8'
    )
    headline = {key: summary[key] for key in ('chosen', 'tuning', 'report', 'usage')}
    print(json.dumps(headline, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
