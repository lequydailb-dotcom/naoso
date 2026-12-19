"""Real-model A/B check: does loading only the needed sections of a skill keep answers as good as the full skill?

Examples:
    python tools/section_ab_eval.py                  (Anthropic, ANTHROPIC_API_KEY, three tries per case)
    python tools/section_ab_eval.py --provider openai --model gpt-5-mini \
        --base-url https://openrouter.ai/api/v1
    python tools/section_ab_eval.py --repeat 5 --out ab.json

Background (owner, 18/11/2026): selective skill loading is merged only if no case gets worse. For every
try, one request goes to the same model twice: first with the full skill as the system text, then with
what section_select picks (the chosen sections plus a list of the skipped ones). Each answer is scored
on the facts a correct reply has to mention (template fields, paths, safety rules) and on forbidden
strings. Exit code 1 means the selective text, averaged over the tries, covered fewer facts or broke
more rules than the full text on at least one case.

All cases are naota-builder requests, since that is the only skill in section_select.MENU_SKILLS; a
skill joining that list should bring cases of its own. Naota answers in any language, so some cases are
written in other languages. Those carry a `task`: the text the model would hand to naota_use_skill,
phrased in the skill's own language as the skill description asks.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _extra in ('server', 'tools'):
    sys.path.insert(0, str(ROOT / _extra))

import section_select  # noqa: E402
from quality_eval import score  # noqa: E402

BANNED = ['\u2014', '\u2013']  # em dash and en dash, both banned by the owner
# Only writing a file inside the old folder is wrong; telling the user "not `Naota/agents/`" is fine.
WRONG_AGENT_DIR = r'Naota/agents/[a-z0-9]'
ASK = (
    'Do not call any tool. Write out exactly what you would create (file path and full file content, '
    'or the tool call with its arguments), then one short line on what the user does next.'
)

CASES = [
    {
        'id': 'agent',
        'ask': 'Tạo giúp mình một agent chuyên viết email chăm sóc khách cũ.',
        'must': [['agents/'], ['type: agent'], ['role:'], ['tags:'], ['slug:']],
        'must_not_re': [WRONG_AGENT_DIR],
    },
    {
        'id': 'agent-en',
        'ask': 'Create an agent that writes cold outreach emails.',
        'must': [['agents/'], ['type: agent'], ['role:'], ['tags:']],
        'must_not_re': [WRONG_AGENT_DIR],
    },
    {
        'id': 'loop',
        'ask': 'Tạo một loop cứ 30 phút kiểm tra đơn hàng mới trên POS rồi báo mình.',
        # The skill prefers the naota_schedule tool over writing Naota/loops/<slug>.md by hand: either is right.
        'must': [['naota_schedule', 'Naota/loops/'], ['enabled: false'], ['mode:']],
        'must_not': [],
    },
    {
        'id': 'plugin',
        'ask': 'Viết plugin tính phí ship theo cân nặng đơn hàng.',
        'must': [['naota_plugin'], ['min_mode'], ['readonly'], ['enabled: false', 'tat', 'off']],
        'must_not': [],
    },
    {
        'id': 'workflow',
        'ask': 'Tạo workflow: một trợ lý viết bài blog, rồi một trợ lý đăng lên Facebook.',
        # Two new assistants: a right answer creates them first, from the Agent template (role:, not description:).
        'must': [
            ['workflows/'],
            ['type: workflow'],
            ['steps:'],
            ["status: 'off'", 'status: "off"', 'status: off'],
            ['role:'],
        ],
        'must_not': [],
        'must_not_re': [r'Naota/workflows/[a-z0-9]', WRONG_AGENT_DIR],
    },
    {
        'id': 'skill',
        'ask': 'Tạo skill viết caption bán hàng cho Facebook.',
        'must': [['skills/'], ['SKILL.md'], ['description:'], ['group:']],
        'must_not': [],
    },
    {
        'id': 'team',
        'ask': 'Lập nhóm chat gồm trợ lý marketing và trợ lý bán hàng.',
        'must': [['naota_team'], ['op'], ['create']],
        'must_not': [],
    },
    {
        'id': 'agent-ja',
        'ask': '古いお客様にフォローメールを書くエージェントを作って。',
        'task': 'tạo agent viết email chăm sóc khách cũ',
        'must': [['agents/'], ['type: agent'], ['role:'], ['tags:'], ['slug:']],
        'must_not_re': [WRONG_AGENT_DIR],
    },
    {
        'id': 'loop-es',
        'ask': 'Crea un loop que revise cada 30 minutos los pedidos nuevos del POS y me avise.',
        'must': [['naota_schedule', 'Naota/loops/'], ['enabled: false'], ['mode:']],
        'must_not': [],
    },
    {
        'id': 'workflow-ru',
        'ask': 'Создай workflow: один помощник пишет статью для блога, другой публикует её в Facebook.',
        'task': 'tạo workflow: trợ lý viết blog rồi trợ lý đăng Facebook',
        'must': [
            ['workflows/'],
            ['type: workflow'],
            ['steps:'],
            ["status: 'off'", 'status: "off"', 'status: off'],
            ['role:'],
        ],
        'must_not': [],
        'must_not_re': [r'Naota/workflows/[a-z0-9]', WRONG_AGENT_DIR],
    },
]


# JSON keys ("mode": "full") and keyword arguments (mode = "full") are rewritten to the YAML form
# (mode: full), so a tool call scores the same whatever notation the model picked.
_JSON_KEY = re.compile(r'"([A-Za-z_]+)"\s*:\s*')
_KWARG = re.compile(r'\b([A-Za-z_]+)\s*=\s*(?!=)')


def grade(answer: str, case: dict) -> dict:
    """Score one answer against a case: covered facts, missing facts, and broken rules."""
    as_yaml = _KWARG.sub(r'\1: ', _JSON_KEY.sub(r'\1: ', answer))
    forbidden = list(case.get('must_not', [])) + BANNED
    result = score(as_yaml, case['must'], forbidden)
    for pattern in case.get('must_not_re', []):
        if re.search(pattern, answer):
            result['violations'].append(pattern)
    return result


def variants(skill_text: str, request: str, task: str = '') -> dict:
    """Both system texts for one request: the full skill, and the section_select pick (None if it
    would load the full skill anyway). As in for_skill, the model's task and the user's words are
    matched together."""
    combined = ' '.join(part for part in (task, request) if part)
    selection = section_select.select(skill_text, combined, section_select.SKILL_MIN_CHARS)
    if selection is None:
        return {'whole': skill_text, 'selected': None}
    skipped = '; '.join(f'"{title}"' for title, _first, _last in selection.left_out)
    reminder = (
        f'\n\n[Other parts of this skill, not loaded: {skipped}. If the task needs one, call '
        'naota_use_skill(name="naota-builder", section="<title>"), or full=true for the whole skill.]'
    )
    return {'whole': skill_text, 'selected': selection.text + reminder}


def _post_json(url: str, headers: dict, body: dict) -> dict:
    import httpx

    response = httpx.post(url, timeout=180, headers=headers, json=body)
    response.raise_for_status()
    return response.json()


def ask_model(a, system: str, user: str) -> tuple[str, int]:
    """Send one request; return the answer text and the input token count the provider reported."""
    if a.provider != 'anthropic':
        token = os.getenv('OPENAI_API_KEY') or os.getenv('OPENROUTER_API_KEY') or 'proxy-injected'
        endpoint = (a.base_url or 'https://api.openai.com/v1').rstrip('/') + '/chat/completions'
        conversation = [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': user},
        ]
        payload = _post_json(
            endpoint,
            {'Authorization': f'Bearer {token}'},
            {'model': a.model, 'messages': conversation},
        )
        usage = payload.get('usage') or {}
        reply = payload['choices'][0]['message']['content'] or ''
        return reply, int(usage.get('prompt_tokens') or 0)

    token = os.getenv('ANTHROPIC_API_KEY') or 'proxy-injected'
    payload = _post_json(
        a.base_url or 'https://api.anthropic.com/v1/messages',
        {
            'x-api-key': token,
            'anthropic-version': '2023-06-01',
            'content-type': 'application/json',
        },
        {
            'model': a.model,
            'max_tokens': 2000,
            'system': system,
            'messages': [{'role': 'user', 'content': user}],
        },
    )
    blocks = payload.get('content') or []
    reply = ''.join(blk.get('text', '') for blk in blocks if blk.get('type') == 'text')
    usage = payload.get('usage') or {}
    return reply, int(usage.get('input_tokens') or 0)


SYSTEM_HEAD = (
    "You are Naota, the owner's assistant. Follow the skill below exactly; it is your "
    'instructions for this request.\n\n'
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--provider', choices=('anthropic', 'openai'), default='anthropic')
    parser.add_argument('--model', default='claude-sonnet-5-5')
    parser.add_argument('--base-url', default='')
    parser.add_argument('--repeat', type=int, default=3)
    default_skill = ROOT / '.claude' / 'skills' / 'naota-builder' / 'SKILL.md'
    parser.add_argument('--skill', default=str(default_skill))
    parser.add_argument('--only', default='')
    parser.add_argument('--out', default='')
    return parser


def _run_case(a, case: dict, texts: dict) -> dict:
    """All tries of one case for both variants: {'whole': [...], 'selected': [...]}."""
    tries = {'whole': [], 'selected': []}
    prompt = case['ask'] + '\n\n' + ASK
    for _attempt in range(a.repeat):
        for label in ('whole', 'selected'):
            started = time.time()
            reply, input_tokens = ask_model(a, SYSTEM_HEAD + texts[label], prompt)
            graded = grade(reply, case)
            tries[label].append(
                {
                    'coverage': graded['coverage'],
                    'missing': graded['missing'],
                    'violations': graded['violations'],
                    'input_tokens': input_tokens,
                    'seconds': round(time.time() - started, 1),
                    'answer': reply,
                }
            )
    return tries


def _summary_line(case_id: str, coverage: dict, tokens: dict, is_worse: bool) -> str:
    base, picked = tokens['whole'], tokens['selected']
    change = (picked - base) * 100 / max(1, base)
    verdict = 'WORSE' if is_worse else 'ok'
    return (
        f'{case_id:<10} coverage {coverage["whole"]:.2f} -> {coverage["selected"]:.2f}   '
        f'input tokens {base:,.0f} -> {picked:,.0f} ({change:+.0f}%)   {verdict}'
    )


def main(argv=None) -> int:
    a = _parser().parse_args(argv)
    skill = Path(a.skill).read_text(encoding='utf-8')
    wanted = set(a.only.split(',')) if a.only else None
    report = []
    worse_cases = 0
    for case in CASES:
        case_id = case['id']
        if wanted is not None and case_id not in wanted:
            continue
        texts = variants(skill, case['ask'], case.get('task', ''))
        if texts['selected'] is None:
            print(f'{case_id:<10} section_select loads the whole skill: nothing to compare')
            report.append({'id': case_id, 'selected': None})
            continue
        tries = _run_case(a, case, texts)
        coverage = {k: statistics.mean(t['coverage'] for t in runs) for k, runs in tries.items()}
        tokens = {k: statistics.mean(t['input_tokens'] for t in runs) for k, runs in tries.items()}
        broken = {k: sum(len(t['violations']) for t in runs) for k, runs in tries.items()}
        is_worse = (
            coverage['selected'] < coverage['whole'] - 1e-9 or broken['selected'] > broken['whole']
        )
        worse_cases += int(is_worse)
        print(_summary_line(case_id, coverage, tokens, is_worse))
        report.append(
            {
                'id': case_id,
                'coverage': coverage,
                'input_tokens': tokens,
                'violations': broken,
                'worse': is_worse,
                'tries': tries,
            }
        )
    print(f'\ncases worse: {worse_cases}')
    if a.out:
        summary = {'model': a.model, 'provider': a.provider, 'repeat': a.repeat, 'cases': report}
        Path(a.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'written: {a.out}')
    return 1 if worse_cases else 0


if __name__ == '__main__':
    sys.exit(main())
