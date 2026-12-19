"""Chat controls for the background scorecard (tool ``naota_tune``, added 10/11/2026).

How background jobs choose a model has no settings page: the owner tells Naota in words and Naota adjusts
job_scorecard.py. This module maps those requests onto a few operations and replies with JSON that the chat model
rephrases for the owner. Only the owner may call it (mcp_hub.OWNER_ONLY_TOOLS).
"""

from __future__ import annotations

import json

import core_loop
import job_scorecard
import tool_pins

OPS = ('status', 'intent', 'feedback', 'teach', 'set', 'undo')

# Filled in by main.py: callables that save and list the self-learning lessons Naota Core keeps for a brain.
_HOOKS = {'teach': None, 'lessons': None}

_INTENT_NAMES = {'save': 'tiết kiệm', 'balanced': 'cân bằng', 'sure': 'chắc chắn'}
_INTENT_EFFECTS = {
    'save': 'việc nền bắt đầu ở model nhẹ hơn và thử hạ bậc sớm hơn',
    'balanced': 'việc nền tự cân giữa được việc và đỡ tốn',
    'sure': 'việc nền bắt đầu ở model mạnh hơn và không tự hạ bậc',
}
_LESSON_MAX = 300
_NOTE_MAX = 200
_STATUS_NOTE = (
    'Mỗi việc nền tự tìm model nhẹ nhất làm được việc: hỏng do model thì lần sau leo một bậc, chạy tốt '
    'nhiều lần thì thử xuống một bậc. `fails` chỉ đếm lần hỏng do model. `knobs` là các núm Naota '
    'Core tự chỉnh; mã thay đổi dạng k12 hay số đều hoàn lại được bằng op=undo.'
)
_PINS_NOTE = (
    'Công cụ mỗi brain hay gọi được hiện thẳng, khỏi một vòng tìm. calls_direct là số '
    'lần gọi thẳng (đã bớt vòng tìm), calls_after_search là số lần còn phải tìm trước. '
    'Tắt: op=set knob=tools.pin_limit value=0.'
)


def wire(*, teach=None, lessons=None) -> None:
    _HOOKS['teach'] = teach
    _HOOKS['lessons'] = lessons


def _reply(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _refuse(message: str, **extra) -> str:
    return _reply({'ok': False, 'error': message, **extra})


def _resolve_job(text: str):
    """(job key, None) when the owner's words point at one job; ('', error payload) otherwise, with every candidate
    listed when several match so the chat can ask which one."""
    candidates = job_scorecard.find(text)
    if not candidates:
        return '', {
            'ok': False,
            'error': 'không tìm thấy việc nào khớp',
            'hint': 'gọi op=status để xem danh sách việc',
        }
    for item in candidates:
        if item['job'] == text:
            return item['job'], None
    if len(candidates) == 1:
        return candidates[0]['job'], None
    return '', {
        'ok': False,
        'error': 'nhiều việc khớp, hỏi lại người dùng là việc nào',
        'matches': candidates,
    }


def _op_status(args: dict, vault_root: str) -> str:
    report = job_scorecard.status()
    report['intent_label'] = _INTENT_NAMES.get(report['intent'], report['intent'])
    report['ok'] = True
    report['note'] = _STATUS_NOTE
    report.update(core_loop.status())
    report['pinned_tools'] = tool_pins.status()
    report['pinned_tools_note'] = _PINS_NOTE
    list_lessons = _HOOKS['lessons']
    if list_lessons and vault_root:
        try:
            report['learning_lessons'] = list_lessons(vault_root)
        except Exception:  # noqa: BLE001
            report['learning_lessons'] = []
    return _reply(report)


def _op_teach(args: dict, vault_root: str) -> str:
    lesson = ' '.join(str(args.get('text') or '').split())
    if not lesson:
        return _refuse('teach cần text: một câu ngắn về cách tự học')
    save = _HOOKS['teach']
    if not save or not vault_root:
        return _refuse('kho bài học chưa sẵn sàng, thử lại sau vài giây')
    lesson = lesson[:_LESSON_MAX]
    try:
        lesson_id = save(vault_root, lesson)
    except Exception as exc:  # noqa: BLE001
        return _refuse(f'không lưu được bài học: {type(exc).__name__}')
    return _reply(
        {
            'ok': True,
            'lesson': f'L{lesson_id}',
            'text': lesson,
            'effect': 'mẻ tự học kế tiếp của brain này đọc bài học này trước khi quyết định ghi gì',
            'revoke': f'naota_memory op=lesson_revoke agent=naota-core id=L{lesson_id}',
        }
    )


def _op_set(args: dict, vault_root: str) -> str:
    name = str(args.get('knob') or '').strip()
    by_id = {knob.id: knob for knob in core_loop.knobs()}
    knob = by_id.get(name)
    if knob is None:
        return _refuse('không có núm này', knobs=sorted(by_id))
    try:
        value = int(args.get('value'))
    except (TypeError, ValueError):
        return _refuse('value phải là số nguyên')
    if value < knob.lo or value > knob.hi:
        return _refuse(f'giá trị phải trong khoảng {knob.lo} đến {knob.hi}')
    note = str(args.get('note') or 'chủ dặn')[:_NOTE_MAX]
    change = core_loop.change(name, value, 'owner', note)
    return _reply(
        {
            'ok': True,
            'knob': name,
            'label': knob.title_vi,
            'value': value,
            'changed': bool(change),
            'id': (change or {}).get('id', ''),
        }
    )


def _op_intent(args: dict, vault_root: str) -> str:
    level = str(args.get('level') or '').strip().lower()
    if level not in job_scorecard.INTENTS:
        return _refuse('level phải là save, balanced hoặc sure')
    named = str(args.get('job') or '').strip()
    job = ''
    if named:
        job, problem = _resolve_job(named)
        if problem:
            return _reply(problem)
    job_scorecard.set_intent(level, job)
    return _reply(
        {
            'ok': True,
            'intent': level,
            'intent_label': _INTENT_NAMES[level],
            'applies_to': job or 'mọi việc nền',
            'effect': _INTENT_EFFECTS[level],
        }
    )


def _op_feedback(args: dict, vault_root: str) -> str:
    job, problem = _resolve_job(str(args.get('job') or '').strip())
    if problem:
        return _reply(problem)
    good = args.get('good') is True
    if not job_scorecard.feedback(job, good, str(args.get('note') or '')[:_NOTE_MAX]):
        return _refuse('việc này chưa chạy lần nào ở chế độ Tự động')
    rows = job_scorecard.status(200)['jobs']
    current = next((row for row in rows if row['job'] == job), {})
    if good:
        effect = 'đã ghi nhận'
    else:
        effect = 'lần chạy tới dùng model mạnh hơn một bậc (nếu còn bậc)'
    return _reply(
        {
            'ok': True,
            'job': job,
            'good': good,
            'model_next_run': current.get('model') or '',
            'effect': effect,
        }
    )


def _op_undo(args: dict, vault_root: str) -> str:
    raw_id = args.get('id')
    change_id = '' if raw_id is None else str(raw_id).strip()
    if not change_id:
        return _refuse('thiếu id của thay đổi (xem op=status, mục changes và knob_changes)')
    restored = core_loop.undo(change_id)
    if not restored:
        return _refuse('không có thay đổi mang id này, hoặc nó đã được hoàn lại')
    return _reply({'ok': True, **restored})


_HANDLERS = {
    'status': _op_status,
    'intent': _op_intent,
    'feedback': _op_feedback,
    'teach': _op_teach,
    'set': _op_set,
    'undo': _op_undo,
}


def run(args: dict, vault_root: str = '') -> str:
    args = args or {}
    op = str(args.get('op') or '').strip().lower()
    handler = _HANDLERS.get(op)
    if handler is None:
        return _refuse('op phải là một trong: ' + ', '.join(OPS))
    return handler(args, vault_root)
