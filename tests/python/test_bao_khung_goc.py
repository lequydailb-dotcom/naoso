"""The result of a colleague (agent) must come BACK to the Chat frame that called it with a "/"
command.

    python tests/run.py bao_khung_goc

The real report: typing "/quy-trinh" in the Chat frame made the page jump to Colleagues and the job
ran there, and the frame that had just been left never learned how it ended. Now every run that
finishes (or fails) pushes one message back to exactly that frame, with a link that reopens the
conversation it ran in."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from pathlib import Path

_SCRATCH = tempfile.mkdtemp(prefix='naota-goc-')
os.environ['NAOTA_STATE_DIR'] = _SCRATCH
os.environ['NAOTA_SESSIONS_DB'] = str(Path(_SCRATCH) / 'conv.db')

import main  # noqa: E402

failed = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


session_store = main.get_store()
origin = session_store.create_session(brain=main._brain_key('brain'), engine='cli', channel='web')
wf_session = session_store.create_session(
    brain=main._brain_key('brain'), engine='cli', channel='workflow:viet-bai'
)


def last_message(sid):
    msgs = session_store.get_messages(sid) or []
    return msgs[-1]['content'] if msgs else ''


posted = asyncio.run(
    main._bao_ve_khung_goc(origin, 'brain', 'workflow', 'viet-bai', wf_session, 'BÀI 1')
)
last_msg = last_message(origin)
record('day duoc tin ve khung goc', posted is True and bool(last_msg))
record('co ten loai va ket qua', 'Quy trình' in last_msg and last_msg.rstrip().endswith('BÀI 1'))
record('co link mo dung cong su VA dung phien', f'(#cs=workflow:viet-bai:{wf_session})' in last_msg)


# With no origin pane (the assistants page was opened directly) nothing is pushed anywhere: pushing
# at random into some session would drop the result into a conversation the user never started.
record(
    'khong co khung goc thi khong day',
    asyncio.run(main._bao_ve_khung_goc('', 'brain', 'workflow', 'viet-bai', wf_session, 'X'))
    is False,
)
record(
    'ket qua rong thi khong day',
    asyncio.run(main._bao_ve_khung_goc(origin, 'brain', 'agent', 'ai-do', wf_session, '  '))
    is False,
)

# An origin equal to the session itself would be a loop: the assistant's own session would receive
# the very message it just produced.
record(
    'khung goc trung phien dang chay thi khong day',
    asyncio.run(
        main._bao_ve_khung_goc(wf_session, 'brain', 'workflow', 'viet-bai', wf_session, 'X')
    )
    is False,
)


# A long result is CUT and says so; the full text lives in the conversation that the link above points to.
long_text = 'x' * (main.TRAN_BAO_KHUNG_GOC + 500)
asyncio.run(main._bao_ve_khung_goc(origin, 'brain', 'workflow', 'viet-bai', wf_session, long_text))
last_msg = last_message(origin)
record(
    'ket qua dai bi cat va noi ra la da cat',
    len(last_msg) < len(long_text) and 'còn nữa' in last_msg,
)

if failed:
    print('\nFAIL:', len(failed), failed)
    raise SystemExit(1)
print('\nOK - bao ve khung goc')
