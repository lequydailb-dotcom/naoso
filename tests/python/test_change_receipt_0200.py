"""A chat turn that creates or edits a schedule, loop, partner, workflow or skill earns a receipt line.

Run:
    python tests/run.py change_receipt
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import tempfile
import time
from pathlib import Path

import change_receipt as cr  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


brain = Path(tempfile.mkdtemp(prefix='naota-receipt-'))
REMINDERS = brain / 'Naota' / 'reminders.json'


def put(rel, text):
    target = brain / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def save_reminders(*rows):
    REMINDERS.write_text(json.dumps({'reminders': list(rows)}), encoding='utf-8')


(brain / 'Naota' / 'loops').mkdir(parents=True)
put('skills/old/SKILL.md', '---\nname: Old skill\n---\nx')
put('agents/lan.md', '---\nname: Lan\n---\nbody')
save_reminders({'id': 'r_old', 'status': 'pending', 'label': 'Old'})

check('no snapshot, no receipt', cr.diff(None, brain) == [])
before = cr.snapshot(brain)
check('unchanged brain gives nothing', cr.diff(before, brain) == [])

time.sleep(0.01)
save_reminders(
    {'id': 'r_old', 'status': 'cancelled', 'label': 'Old'},
    {'id': 'r_new', 'status': 'pending', 'label': 'Báo doanh thu 7h'},
)
put('Naota/loops/quet-don.md', '---\nname: Quét đơn\n---\n')
put('agents/lan.md', '---\nname: Lan (sửa)\n---\nbody 2')
put('skills/viet-email/SKILL.md', '---\nname: "Viết email"\n---\n')

changes = cr.diff(before, brain)
index = {(c['kind'], c['id']): c for c in changes}


def field(kind, cid, key):
    return index.get((kind, cid), {}).get(key)


check(
    'new reminder',
    (field('reminder', 'r_new', 'act'), field('reminder', 'r_new', 'title'))
    == ('new', 'Báo doanh thu 7h'),
)
check('cancelled reminder shows as removed', field('reminder', 'r_old', 'act') == 'removed')
check('new loop with its name', field('loop', 'quet-don', 'title') == 'Quét đơn')
check('edited agent', field('agent', 'lan', 'act') == 'updated')
check('new skill name unquoted', field('skill', 'viet-email', 'title') == 'Viết email')
check('old skill untouched not listed', ('skill', 'old') not in index)

OPEN, CLOSE = '<!-- NAOTA_DOI: ', ' -->'
block = cr.receipt_block(changes, '/brains/shop')
check('block shape', block.startswith(OPEN) and block.endswith(CLOSE))
payload = json.loads(block[len(OPEN) : -len(' -->')])
check(
    'block carries brain and items',
    payload['brain'] == '/brains/shop' and len(payload['items']) == len(changes),
)
hostile = [{'kind': 'loop', 'id': 'x', 'title': 'evil --> <script>', 'act': 'new'}]
check(
    'block cannot be closed early by a title',
    '-->' not in cr.receipt_block(hostile, 'b')[: -len(CLOSE)],
)
check('plain text line names each change', 'Quét đơn' in cr.receipt_text(changes))
empty_snapshot = {kind: {} for kind in ('loop', 'agent', 'workflow', 'skill', 'reminder')}
check('items capped', len(cr.diff(empty_snapshot, brain)) <= cr.MAX_ITEMS)

# A partner's own chat (Partners page) gets no receipt line: a schedule some other flow made in
# the meantime could land there, nobody undoes anything from it, and the work that made it reports
# in its own chat. NAOSO chats keep the line. The diff still runs there, so an assistant the partner
# made without a model still gets one picked.
main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
at_diff = main_py.find(
    'made = await asyncio.to_thread(change_receipt.diff, t.caps_before, _brain_root(t.brain),'
)
at_pick = main_py.find('picked = await asyncio.to_thread(_apply_auto_agent_model,', at_diff)
PUSH = (
    'if made and not t.agent_chat:\n'
    '            await push_to_chat(t.sid, change_receipt.receipt_text(made),'
)
at_push = main_py.find(PUSH, at_pick)
check("a partner's own chat gets no receipt line, other chats still do", at_push > 0)
check(
    "the diff and the model pick still run in a partner's chat",
    0 < at_diff < at_pick < at_push,
)

# A partner's own chat (Partners page) gets no receipt line: a schedule some flow made meanwhile could land
# there, nobody undoes from it, and the work that made it reports in its own chat. NAOSO chats keep the line. The
# diff itself still runs there, so an assistant the partner made without a model still gets one picked.
_main = (SERVER / "main.py").read_text(encoding="utf-8")
_diff_at = _main.find("made = await asyncio.to_thread(change_receipt.diff")
_pick_at = _main.find("picked = await asyncio.to_thread(_apply_auto_agent_model,", _diff_at)
_push_at = _main.find("if made and not t.agent_chat:\n"
                      "            await push_to_chat(t.sid, change_receipt.receipt_text(made),", _pick_at)
check("a partner's own chat gets no receipt line, other chats still do", _push_at > 0)
check("the diff and the model pick still run in a partner's chat", 0 < _diff_at < _pick_at < _push_at)

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
