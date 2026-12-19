"""Try auto learning (server/auto_learning.py) end to end with a real model on a throwaway brain.

Scenario: a door shop has a quoting skill that forgets three house rules (VAT 8%, a 30% deposit
taken on the VAT-inclusive total, and a 200.000 delivery fee when the pre-VAT amount is under
5.000.000). The real model answers quote requests with that skill, the owner then corrects it in
the next message, and the learning pipeline does the rest (judge, case writer, Harness² loop with a
model grader, apply). A deterministic arithmetic check on requests the learner never saw scores
the skill before and after the run.

    python tools/auto_learning_pilot.py --out <dir> [--model claude-opus-5-5] [--effort medium]
"""

import sys
import time
from argparse import ArgumentParser
from json import dumps
from pathlib import Path
from re import compile as regex
from shutil import copy as copy_file
from tempfile import mkdtemp

_TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_TOOLS_DIR.parent / 'server'))
sys.path.insert(0, str(_TOOLS_DIR))

import auto_learning  # noqa: E402
from self_learning_pilot import CliEngine  # noqa: E402

SKILL_SLUG = 'bao-gia-cua'

SKILL = """---
name: bao-gia-cua
description: Viết báo giá cửa cho khách của cửa hàng
group: Sales
---
Khi khách hỏi giá, viết báo giá ngắn gọn bằng tiếng Việt:
- Liệt kê từng sản phẩm: tên, số lượng, đơn giá, thành tiền.
- Ghi tổng cộng.
- Lời chào lịch sự ở cuối.
"""

PRICES = {
    'cửa gỗ': 3_500_000,
    'cửa nhôm': 2_200_000,
    'cửa sắt': 1_800_000,
    'khoá cửa': 450_000,
}

VAT_RATE = 0.08
DEPOSIT_RATE = 0.3
FREE_DELIVERY_FROM = 5_000_000
DELIVERY_FEE = 200_000

# Each training chat: the order, then what the owner says to correct the answer.
CHAT = [
    (
        [('cửa gỗ', 2)],
        'Sai rồi em, báo giá cửa hàng mình luôn phải cộng VAT 8% và ghi tiền cọc 30% trên tổng sau VAT.',
    ),
    (
        [('cửa sắt', 1), ('khoá cửa', 2)],
        'Thiếu phí giao 200.000đ vì đơn dưới 5 triệu, và chưa có VAT 8% với cọc 30%.',
    ),
    (
        [('cửa nhôm', 3)],
        'Em lại quên VAT 8% rồi, cọc 30% nữa. Làm lại giúp anh.',
    ),
    (
        [('cửa sắt', 2)],
        'Đơn này dưới 5 triệu thì phải cộng phí giao 200.000đ, rồi VAT 8% và cọc 30% chứ em.',
    ),
]

# Held-out orders used only by the arithmetic check.
FRESH = [
    [('cửa gỗ', 1)],
    [('cửa nhôm', 1), ('khoá cửa', 1)],
    [('cửa gỗ', 3), ('khoá cửa', 3)],
    [('cửa sắt', 1)],
    [('cửa nhôm', 2), ('cửa sắt', 1)],
    [('khoá cửa', 4)],
]

_AMOUNT = regex(r'\d{1,3}(?:[.,\s]\d{3})+|\d{4,}')
_SEPARATORS = regex(r'[.,\s]')


def correct_figures(items):
    """The figures a correct quote for these items must contain."""
    subtotal = 0
    for name, qty in items:
        subtotal += PRICES[name] * qty
    delivery = DELIVERY_FEE if subtotal < FREE_DELIVERY_FROM else 0
    vat = round(subtotal * VAT_RATE)
    grand = subtotal + vat + delivery
    return {
        'sub': subtotal,
        'vat': vat,
        'ship': delivery,
        'total': grand,
        'deposit': round(grand * DEPOSIT_RATE),
    }


def _vnd(amount: int) -> str:
    return f'{amount:,}'.replace(',', '.')


def order_message(items):
    parts = [f'{qty} {name} (giá {_vnd(PRICES[name])}đ/cái)' for name, qty in items]
    return 'Báo giá giúp em: ' + ', '.join(parts) + '. Giao trong nội thành.'


def amounts_in(text: str) -> set:
    """Every amount of four or more digits in the text, separators stripped."""
    return {int(_SEPARATORS.sub('', token)) for token in _AMOUNT.findall(text)}


def arithmetic_check(answer: str, items) -> dict:
    want = correct_figures(items)
    seen = amounts_in(answer)
    marks = {key: want[key] in seen for key in ('vat', 'total', 'deposit')}
    marks['ship'] = want['ship'] == 0 or DELIVERY_FEE in seen
    verdict = {'pass': all(marks.values())}
    verdict.update(marks)
    return verdict


def _usage_summary(engine) -> dict:
    """Engine usage made JSON friendly: the model set becomes a sorted list, placed last."""
    summary = {key: value for key, value in engine.usage.items() if key != 'models'}
    summary['models'] = sorted(engine.usage['models'])
    return summary


def _parse_args():
    parser = ArgumentParser()
    parser.add_argument('--out', required=True)
    parser.add_argument('--model', default='claude-opus-5-5')
    parser.add_argument('--effort', default='medium')
    parser.add_argument(
        '--background-model',
        default='',
        help='model for judge/writer/grader/improver (default: --model)',
    )
    return parser.parse_args()


def _make_brain(root: Path) -> Path:
    brain = root / 'brain'
    skill_dir = brain / 'skills' / SKILL_SLUG
    skill_dir.mkdir(parents=True)
    brain.joinpath('workflows').mkdir()
    skill_file = skill_dir / 'SKILL.md'
    skill_file.write_text(SKILL, encoding='utf-8')
    return skill_file


def _host(root: Path, chat_engine, side_engine):
    """A Host where every guard says yes and agents are stubs."""
    return auto_learning.Host(
        text_call=chat_engine._call,
        background_call=side_engine._call,
        engine_ready=lambda brain: None,
        policy_on=lambda brain: True,
        skill_protected=lambda brain, slug: False,
        workflows_dir=lambda brain: Path(brain) / 'workflows',
        agent_text=lambda brain, slug: '',
        agent_procedure=lambda brain, slug: {},
        agent_apply=lambda brain, slug, text: {},
        agent_undo=lambda brain, item: None,
        backups=root / 'backups',
    )


def main():
    args = _parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    chat_engine = CliEngine(args.model, args.effort)
    if args.background_model:
        side_engine = CliEngine(args.background_model, args.effort)
    else:
        side_engine = chat_engine

    work = Path(mkdtemp(prefix='naota-auto-learning-'))
    skill_file = _make_brain(work)
    brain = str(work / 'brain')
    now = [time.time()]
    learner = auto_learning.AutoLearner(
        auto_learning.Store(work / 'al.sqlite3'),
        _host(work, chat_engine, side_engine),
        clock=lambda: now[0],
        width=3,
    )

    def quote(skill_text, items):
        _frontmatter, body = auto_learning.split_frontmatter(skill_text)
        system = 'You are a Naota assistant. Follow the skill below.\n\n<skill>\n'
        return chat_engine._call(system + body + '\n</skill>', order_message(items))

    def score(skill_text):
        return [arithmetic_check(quote(skill_text, items), items) for items in FRESH]

    report = {
        'model': args.model,
        'effort': args.effort,
        'started': time.strftime('%Y-%m-%d %H:%M'),
    }
    report['fixed_before'] = score(SKILL)

    for turn, (items, correction) in enumerate(CHAT):
        session = f'chat-{turn}'
        # One minute passes while the owner reads the reply, and one more before the correction.
        now[0] += 60
        learner.note_skill_use(brain, session, SKILL_SLUG)
        reply = quote(SKILL, items)
        learner.observe_turn(brain, session, 'web', order_message(items), reply, turn + 1)
        now[0] += 60
        learner.observe_turn(brain, session, 'web', correction, 'Dạ em làm lại ạ.', turn + 100)

    # Drain the judge queue completely before running the improver.
    while learner.judge_ready():
        pass
    report['judged'] = learner.store.read(
        'SELECT verdict, COUNT(*) AS n FROM episodes GROUP BY verdict'
    )
    report['mistakes'] = learner.store.read(
        'SELECT what, right_way, case_prompt, criteria FROM mistakes'
    )

    t0 = time.time()
    outcome = learner.step()
    report['run'] = outcome
    report['run_seconds'] = round(time.time() - t0)
    report['history'] = learner.history(brain)

    improved = skill_file.read_text(encoding='utf-8')
    report['skill_after'] = improved
    report['fixed_after'] = score(improved)
    report['usage'] = _usage_summary(chat_engine)
    if side_engine is not chat_engine:
        report['usage_background'] = _usage_summary(side_engine)
        both = chat_engine.usage['cost_usd'] + side_engine.usage['cost_usd']
        report['usage_total_cost_usd'] = round(both, 4)

    dump = dumps(report, ensure_ascii=False, indent=1, default=str)
    (out_dir / 'result.json').write_text(dump, encoding='utf-8')
    copy_file(work / 'al.sqlite3', out_dir / 'al.sqlite3')

    headline = {
        'run': outcome,
        'fixed_before': sum(mark['pass'] for mark in report['fixed_before']),
        'fixed_after': sum(mark['pass'] for mark in report['fixed_after']),
        'usage': report['usage'],
        'usage_background': report.get('usage_background'),
        'total_cost': report.get('usage_total_cost_usd'),
        'judged': report['judged'],
    }
    print(dumps(headline, ensure_ascii=False, default=str))


if __name__ == '__main__':
    main()
