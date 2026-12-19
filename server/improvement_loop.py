"""The self-learning loop: improve one skill text round by round, then judge it on sealed cases.

Each round follows the sequential recursion of Harness² (`run_sequential` in harness2/core/recursion.py,
pin 1cfe254e). From the same tuning evidence two proposals are written, one about HOW the work is done
(INV) and one about the business procedure itself (DOM). Both are rolled out on the tuning cases, and a
composition over that round's pool becomes the current version for the next round.

Where selection differs from upstream, Naota's own contract applies:

- the baseline is always in the running and keeps ties; another version wins only when its tuning score
  beats the baseline's by more than the margin;
- the winner is judged once on the sealed qualification cases, in pairs with the baseline, keeping every
  repeat, and only that report says whether it helped;
- the improver never sees a qualification case, its answer or its output (the tests pin this boundary);
- nothing gets applied here: the owner receives a report and a candidate text.

The engines are plain callables handed in by the caller, so tests drive the loop with fakes and a pilot
or the product drives it with the brain's chosen engine:
solve(skill_text, prompt) returns text, improve(instructions) returns text, and check(case, output)
returns a dict with "pass" (bool), "score" (float) and "feedback" (str).
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

# The two directions a proposal may take; each fills the "Change ONE thing about ..." line.
ANGLES = dict(
    INV='how the work is done: the steps, checks and output discipline that would have avoided'
    ' the failures seen, without changing what the business wants',
    DOM='the business procedure itself: the conventions, exceptions and decision rules of this'
    ' kind of work that the failures show are missing or wrong',
)
MAX_SKILL_CHARS = 12_000
MIN_SKILL_CHARS = 20
# Share of engine calls in one batch allowed to fail before the run gives up.
MAX_ERROR_SHARE = 0.2
# Sealed pairs, one repeat each: this many wins with no loss gives a sign test p of about 0.008.
EARLY_WINS = 8
_EVIDENCE_OUTPUT_CHARS = 1500
_NOTE_CHARS = 200
_SIGNIFICANCE = 0.05
_OWNER_CONTEXT = '\n## What the owner said in real use\n{}\n'
_SKILL_OPEN, _SKILL_CLOSE = '<skill>', '</skill>'


@dataclass(frozen=True)
class Case:
    id: str
    family: str
    split: str  # 'tuning' or 'qualification'
    prompt: str
    answer: object


@dataclass
class Rollout:
    version: str
    case_id: str
    repeat: int
    output: str
    passed: bool
    score: float
    feedback: str
    seconds: float
    error: bool = False


@dataclass
class LoopResult:
    versions: dict = field(default_factory=dict)  # version label -> its skill text
    notes: dict = field(default_factory=dict)  # version label -> why it was kept or refused
    tuning: dict = field(default_factory=dict)  # version label -> mean score on tuning cases
    chosen: str = 'base'
    qualification: list = field(default_factory=list)  # sealed Rollout rows, base and chosen
    report: dict = field(default_factory=dict)
    calls: dict = field(default_factory=lambda: {'solve': 0, 'improve': 0})

    def to_dict(self) -> dict:
        digests = {}
        for label, text in self.versions.items():
            digests[label] = hashlib.sha256(text.encode('utf-8')).hexdigest()
        return {
            'chosen': self.chosen,
            'tuning': self.tuning,
            'notes': self.notes,
            'report': self.report,
            'calls': self.calls,
            'version_hashes': digests,
        }


def _failed(row) -> bool:
    return bool(getattr(row, 'error', False))


def _tuning_evidence(cases: dict, rollouts: list, label: str, limit: int = 6000) -> str:
    """What the improver may read about one version: task, output and checker note per tuning case.

    Rows where the engine failed are skipped since they say nothing about the skill. A qualification
    row should never arrive here; if one does, refuse instead of leaking it.
    """
    blocks = []
    for row in (scored for scored in rollouts if not _failed(scored)):
        case = cases[row.case_id]
        if case.split != 'tuning':
            raise ValueError('evidence_boundary')
        mark = 'PASS' if row.passed else 'FAIL'
        output = row.output[:_EVIDENCE_OUTPUT_CHARS]
        blocks.append(
            f'### Case {case.id} ({mark}, score {row.score:.2f})\n'
            + f'Task:\n{case.prompt}\n\n'
            + f'Output of version {label}:\n{output}\n\n'
            + f'Checker: {row.feedback}'
        )
    return '\n\n'.join(blocks)[: 4 * limit]


def propose_instructions(
    angle: str, current: str, evidence: str, history: str = '', context: str = ''
) -> str:
    """Prompt for one proposal that changes a single thing seen from `angle` (INV or DOM)."""
    rules = (
        'Rules: keep everything that works; do not paste case data, names or answers into the'
        ' skill; write rules that generalise to new cases of the same work; keep it concise; if the'
        ' evidence shows no fixable failure, return the current skill unchanged.\n'
    )
    prompt = (
        'You improve a skill: written instructions an AI assistant follows for one kind of work.\n'
        + f'Change ONE thing about {ANGLES[angle]}.\n'
        + rules
        + 'Return ONLY the full new skill text between <skill> and </skill>.\n\n'
        + f'## Current skill\n<current>\n{current}\n</current>\n\n'
        + f'## Tuning evidence\n{evidence}\n'
    )
    if context:
        prompt += _OWNER_CONTEXT.format(context)
    if history:
        prompt += f'\n## Earlier attempts in this run\n{history}\n'
    return prompt


def compose_instructions(current: str, pool: list, context: str = '') -> str:
    """Prompt that merges the round's candidates (label, text, tuning score) into one skill."""
    entries = [
        f'## Candidate {name} (tuning score {mean:.2f})\n<candidate>\n{body}\n</candidate>'
        for name, body, mean in pool
    ]
    task = (
        'Below are the current skill and candidate revisions with their scores on the same tuning'
        ' cases. Write one skill that keeps what helped, drops what hurt or did nothing, and stays'
        ' coherent and concise. Do not paste case data or answers. If nothing helped, return the'
        ' current skill unchanged.\n'
    )
    prompt = (
        'You combine improvements to a skill: written instructions an AI assistant follows for one'
        + ' kind of work.\n'
        + task
        + 'Return ONLY the full skill text between <skill> and </skill>.\n\n'
        + f'## Current skill\n<current>\n{current}\n</current>\n\n'
        + '\n\n'.join(entries)
        + '\n'
    )
    if context:
        prompt += _OWNER_CONTEXT.format(context)
    return prompt


def extract_skill(text: str) -> str:
    """Pull the skill out of the last <skill>...</skill> span; refuse a missing or odd-sized one."""
    opening = text.find(_SKILL_OPEN)
    closing = text.rfind(_SKILL_CLOSE)
    if opening < 0 or closing <= opening:
        raise ValueError('skill_not_returned')
    body = text[opening + len(_SKILL_OPEN) : closing].strip()
    if len(body) < MIN_SKILL_CHARS or len(body) > MAX_SKILL_CHARS:
        raise ValueError('skill_size')
    return body


def sign_test(wins: int, losses: int) -> float:
    """Exact two-sided sign test over the pairs that were not tied; returns the p-value."""
    trials = wins + losses
    if trials:
        smaller = min(wins, losses)
        one_side = sum(math.comb(trials, count) for count in range(smaller + 1)) / 2**trials
        return min(1.0, one_side * 2)
    return 1.0  # no untied pair: nothing to test


class LoopStopped(Exception):
    """Raised when the owner cancels the run."""


class EngineUnavailable(Exception):
    """So many engine calls failed that no honest verdict is possible, so the run fails."""


def _same_text(a: str, b: str) -> bool:
    """Equal once runs of whitespace are collapsed."""
    return a.split() == b.split()


def _mean_score(rows: list) -> float:
    """Mean score over rows that got an answer; an engine failure is unknown, not a zero."""
    scores = [row.score for row in rows if not _failed(row)]
    if not scores:
        return 0.0
    return round(sum(scores) / len(scores), 4)


def _split_arms(rows: list) -> tuple:
    return [row for row in rows if row.version == 'base'], [
        row for row in rows if row.version != 'base'
    ]


class Loop:
    def __init__(
        self,
        cases: list,
        *,
        solve: Callable,
        improve: Callable,
        check: Callable,
        width: int = 4,
        clock: Callable[[], float] = time.monotonic,
        on_event: Callable = lambda kind, data: None,
        stop: Callable[[], bool] = lambda: False,
        context: str = '',
    ):
        """`context` holds what the owner said about real mistakes, taken from chat corrections.

        It never contains a qualification case. The improver may read it; the sealed verdict still
        decides.
        """
        unique_ids = {case.id for case in cases}
        known_splits = all(case.split in ('tuning', 'qualification') for case in cases)
        if len(unique_ids) != len(cases) or not known_splits:
            raise ValueError('invalid_cases')
        tuning = [case for case in cases if case.split == 'tuning']
        sealed = [case for case in cases if case.split == 'qualification']
        # A family the improver already saw while tuning cannot also judge the result.
        if {case.family for case in tuning} & {case.family for case in sealed}:
            raise ValueError('family_in_both_splits')
        self.cases = {case.id: case for case in cases}
        self.tuning = tuning
        self.qualification = sealed
        if not tuning or not sealed:
            raise ValueError('both_splits_required')
        self.solve = solve
        self.improve = improve
        self.check = check
        self.width = width
        self.clock = clock
        self.on_event = on_event
        self.stop = stop
        self.context = context
        self.result, self.errors = LoopResult(), 0

    def _halt_if_cancelled(self):
        if self.stop():
            raise LoopStopped()

    def _rollout_one(self, label: str, skill: str, case: Case, repeat: int) -> Rollout:
        self._halt_if_cancelled()
        began = self.clock()
        crashed = False
        try:
            output = self.solve(skill, case.prompt)
            # A model grader may fail as well; it is treated the same way as the solver.
            verdict = self.check(case, output)
        except Exception as exc:  # noqa: BLE001 - engine failure is unknown, never a wrong answer
            if isinstance(exc, LoopStopped):
                raise
            crashed = True
            output = f'<engine error: {type(exc).__name__}>'
            verdict = {'pass': False, 'score': 0.0, 'feedback': 'engine error'}
        elapsed = self.clock() - began
        return Rollout(
            version=label,
            case_id=case.id,
            repeat=repeat,
            output=output,
            passed=bool(verdict['pass']),
            score=float(verdict['score']),
            feedback=str(verdict.get('feedback', '')),
            seconds=elapsed,
            error=crashed,
        )

    def _execute(self, jobs: list) -> list:
        workers = max(1, self.width)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            finished = list(executor.map(lambda job: self._rollout_one(*job), jobs))
        self.result.calls['solve'] += len(jobs)
        broken = sum(row.error for row in finished)
        self.errors += broken
        if broken > max(1, len(finished) * MAX_ERROR_SHARE):
            raise EngineUnavailable(f'{broken} of {len(finished)} engine calls failed')
        return finished

    def _roll_version(self, label: str, skill: str, cases: list, repeats: int = 1) -> list:
        jobs = []
        for case in cases:
            jobs.extend((label, skill, case, repeat) for repeat in range(1, repeats + 1))
        finished = self._execute(jobs)
        summary = {'version': label, 'rows': len(finished), 'mean': _mean_score(finished)}
        self.on_event('rolled', summary)
        return finished

    def _ask_improver(self, instructions: str, fallback: str, label: str) -> str:
        notes = self.result.notes
        # Two tries per stage, matching upstream STAGE_ATTEMPTS; then the current text stands.
        for _ in range(2):
            self._halt_if_cancelled()
            self.result.calls['improve'] += 1
            try:
                proposal = extract_skill(self.improve(instructions))
            except Exception as problem:  # noqa: BLE001 - a bad answer falls back, it never crashes
                if isinstance(problem, LoopStopped):
                    raise
                notes[label] = f'fell_back: {type(problem).__name__}: {problem}'[:_NOTE_CHARS]
            else:
                notes[label] = 'kept_current' if _same_text(proposal, fallback) else 'changed'
                return proposal
        return fallback

    def _try_version(self, label: str, text: str, repeats: int) -> list:
        self.result.versions[label] = text
        scored = self._roll_version(label, text, self.tuning, repeats)
        self.result.tuning[label] = _mean_score(scored)
        return scored

    def _history_text(self, labels: list) -> str:
        outcome = self.result
        lines = [
            f'- {name}: tuning score {outcome.tuning[name]:.2f}, {outcome.notes.get(name, "")}'
            for name in labels
        ]
        return '\n'.join(lines)

    def _pick(self, base_skill: str, margin: float) -> str:
        """Best tuning version that really differs from the baseline, or 'base'.

        A text equal to the baseline is not a candidate: an unchanged re-roll that happens to score
        higher is luck, not improvement. Ties between rounds favour a composition.
        """
        outcome = self.result
        contenders = [
            name
            for name in outcome.tuning
            if name != 'base' and not _same_text(outcome.versions[name], base_skill)
        ]
        if not contenders:
            return 'base'
        leader = max(contenders, key=lambda name: (outcome.tuning[name], name.startswith('c')))
        if outcome.tuning[leader] > outcome.tuning['base'] + margin:
            return leader
        return 'base'

    def _sealed_stepwise(self, arms: tuple, repeats: int) -> list:
        collected, repeat = [], 0
        while repeat < repeats:
            repeat += 1
            collected.extend(
                self._execute(
                    [(n, t, case, repeat) for case in self.qualification for n, t in arms]
                )
            )
            if repeat < repeats and self._answer_is_clear(collected):
                self.result.notes['qualification'] = f'early_stop_after_{repeat}'
                return collected
        return collected

    @staticmethod
    def _answer_is_clear(collected: list) -> bool:
        """Clear early: no more wins than losses, or EARLY_WINS wins with no loss or regression."""
        interim = paired_report(*_split_arms(collected))
        tally = interim['outcomes']
        if tally['loss'] >= tally['win']:
            return True
        return tally['win'] >= EARLY_WINS and not tally['loss'] and not interim['regressions']

    def run(
        self,
        base_skill: str,
        *,
        k: int = 1,
        tuning_repeats: int = 1,
        qualification_repeats: int = 2,
        margin: float = 0.0,
        early_stop: bool = False,
    ) -> LoopResult:
        """Run `k` rounds, choose a version and, when one beats the baseline, judge it.

        With `early_stop` the sealed pairs run one repeat at a time and stop as soon as the answer is
        clear: the candidate wins no more cases than it loses (it cannot come out as helped), or it
        wins EARLY_WINS cases with no loss and no regression. The same report judges either way.
        """
        outcome = self.result
        current = base_skill
        current_rows = self._try_version('base', base_skill, tuning_repeats)
        tried = []
        for round_no in range(1, k + 1):
            evidence = _tuning_evidence(self.cases, current_rows, 'current')
            earlier = self._history_text(tried)
            pool = [('current', current, _mean_score(current_rows))]
            for angle in ('INV', 'DOM'):
                name = angle.lower() + str(round_no)
                prompt = propose_instructions(angle, current, evidence, earlier, self.context)
                text = self._ask_improver(prompt, current, name)
                self._try_version(name, text, tuning_repeats)
                pool.append((name, text, outcome.tuning[name]))
                tried.append(name)
            name = 'c' + str(round_no)
            merged = self._ask_improver(
                compose_instructions(current, pool, self.context), current, name
            )
            current_rows = self._try_version(name, merged, tuning_repeats)
            current = merged
            tried.append(name)
        outcome.chosen = self._pick(base_skill, margin)
        self.on_event('chosen', {'chosen': outcome.chosen, 'tuning': outcome.tuning})
        if outcome.chosen == 'base':
            outcome.report = {
                'verdict': 'keep_base',
                'reason': 'no_tuning_improvement',
                'engine_errors': self.errors,
            }
            return outcome
        # Each sealed case runs baseline and candidate side by side, so an outage or a rate limit
        # lands on both arms alike.
        arms = (('base', base_skill), (outcome.chosen, outcome.versions[outcome.chosen]))
        if not early_stop:
            sealed_jobs = [
                (name, text, case, repeat)
                for case in self.qualification
                for repeat in range(1, qualification_repeats + 1)
                for name, text in arms
            ]
            rows = self._execute(sealed_jobs)
        else:
            rows = self._sealed_stepwise(arms, qualification_repeats)
        self.on_event(
            'rolled', {'version': 'qualification', 'rows': len(rows), 'mean': _mean_score(rows)}
        )
        outcome.qualification = rows
        outcome.report = paired_report(*_split_arms(rows))
        outcome.report['engine_errors'] = self.errors
        if early_stop:
            outcome.report['repeats'] = max(row.repeat for row in rows)
        return outcome


def _pass_rate(rows: list) -> float:
    return round(sum(row.passed for row in rows) / max(1, len(rows)), 4)


def _verdict(outcomes: dict, p_value: float, regressions: list) -> str:
    significant = p_value < _SIGNIFICANCE
    if significant and outcomes['loss'] > outcomes['win']:
        return 'hurt'
    if regressions:
        return 'regression'
    if significant and outcomes['win'] > outcomes['loss']:
        return 'helped'
    return 'inconclusive'


def paired_report(base_rows: list, cand_rows: list) -> dict:
    """Compare candidate with baseline per qualification case and run a sign test.

    A case scores the mean over its valid pairs, where both arms answered. A pair where either arm
    hit an engine error is dropped and counted, never scored as a wrong answer.
    """
    candidate_by_key = {(row.case_id, row.repeat): row for row in cand_rows}
    baseline_by_key = {(row.case_id, row.repeat): row for row in base_rows}
    by_case = {}
    for key in sorted(baseline_by_key):
        baseline_row = baseline_by_key[key]
        candidate_row = candidate_by_key.get(key)
        usable = (
            candidate_row is not None and not _failed(baseline_row) and not _failed(candidate_row)
        )
        if usable:
            by_case.setdefault(key[0], []).append((baseline_row, candidate_row))
    kept = sum(len(pairs) for pairs in by_case.values())
    dropped = len(baseline_by_key) - kept
    per_case = []
    for case_id in sorted(by_case):
        pairs = by_case[case_id]
        baseline_side = [pair[0] for pair in pairs]
        candidate_side = [pair[1] for pair in pairs]
        baseline_mean, candidate_mean = _mean_score(baseline_side), _mean_score(candidate_side)
        if candidate_mean > baseline_mean:
            outcome = 'win'
        elif candidate_mean < baseline_mean:
            outcome = 'loss'
        else:
            outcome = 'tie'
        per_case.append(
            {
                'case': case_id,
                'base': baseline_mean,
                'candidate': candidate_mean,
                'outcome': outcome,
                'pairs': len(pairs),
                'base_pass': sum(row.passed for row in baseline_side),
                'candidate_pass': sum(row.passed for row in candidate_side),
            }
        )
    outcomes = {
        name: sum(entry['outcome'] == name for entry in per_case) for name in ('win', 'tie', 'loss')
    }
    p_value = sign_test(outcomes['win'], outcomes['loss'])
    # Spec Q04: a better total never excuses breaking what the baseline got fully right. A case the
    # baseline passed on every pair but the candidate missed at least once is a regression, and one
    # is enough to refuse "helped". With a nondeterministic engine this is cautious on purpose: a
    # flaky miss blocks rather than slips through.
    regressions = [
        entry['case']
        for entry in per_case
        if entry['base_pass'] == entry['pairs'] and entry['candidate_pass'] < entry['base_pass']
    ]
    baseline_valid, candidate_valid = [], []
    for pairs in by_case.values():
        baseline_valid.extend(pair[0] for pair in pairs)
        candidate_valid.extend(pair[1] for pair in pairs)
    return {
        'verdict': _verdict(outcomes, p_value, regressions),
        'outcomes': outcomes,
        'p_value': round(p_value, 4),
        'regressions': regressions,
        'dropped_pairs': dropped,
        'base_mean': _mean_score(baseline_valid),
        'candidate_mean': _mean_score(candidate_valid),
        'base_pass_rate': _pass_rate(baseline_valid),
        'candidate_pass_rate': _pass_rate(candidate_valid),
        'cases': per_case,
    }


def to_json(result: LoopResult) -> str:
    return json.dumps(result.to_dict(), ensure_ascii=False, indent=2)
