"""A bot finds its Agent's documents whichever folder their stored path starts from.

    python tests/run.py bot_agent_doc_paths      (no network)

On Windows without a login: the bot's Agent had its schedule-and-price file in its Documents
section, stored as "dự án web/naota/brains/Brain Default/wiki/chu-de/lich-hoc-gia-ban-bke.md", and
still the bot told the customer it had no information. The Documents drawer stores a path from
the BROWSE CEILING (`main._files_ceiling`), which is the whole drive on a computer without a login,
while `chatbot_runtime.bot_doc_files` read it from the brain root. That file does not exist, so
the bot had no document at all (`chatbot_grounding._ung_vien` drops a path that is not a file).

Guarded here: a path from the drive, a path from the brain (as before), Windows separators, a
brain copied elsewhere, a brain folder name in another Unicode form, and that nothing outside the
bot's brain gets in.
"""

import _paths  # noqa: F401  (adds server/ to sys.path)
import contextlib
import os
import sys
import tempfile
import unicodedata
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-docpaths-')
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import chatbot_grounding  # noqa: E402
import chatbot_runtime  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def write_note(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


DRIVE = Path(tempfile.mkdtemp(prefix='drive-')).resolve()  # plays the part of "D:/"
BRAIN_FROM_DRIVE = 'dự án web/naota/brains/Brain Default/'
BRAIN = DRIVE / BRAIN_FROM_DRIVE
SCHEDULE = 'wiki/chu-de/lich-hoc-gia-ban-bke.md'
PRICE_LIST = 'sources/bang-gia.md'
write_note(
    BRAIN / SCHEDULE,
    '# Lịch học và giá bán\nLớp BKE học tối thứ hai và thứ năm, học phí 2.500.000 đồng một khoá.\n',
)
write_note(BRAIN / PRICE_LIST, '# Bảng giá\nGiá sỉ từ 100 chai.\n')
write_note(DRIVE / 'secret.md', '# Ngoài brain\nkhông được thấy\n')
write_note(BRAIN.parent / 'Other Brain' / 'note.md', '# Brain khác\n')

agent_meta = {}
chatbot_runtime._deps['read_agent'] = lambda brain, slug: (agent_meta, '')
chatbot_runtime._deps['brain_root'] = lambda brain: str(BRAIN)
BOT = {'id': 'b1', 'brain': 'Brain Default', 'agent': {'brain': 'Brain Default', 'slug': 'tu-van'}}


def resolve_documents(*stored_paths):
    """Pins `stored_paths` on the Agent and returns what the bot reads them as."""
    pinned = [{'id': str(n), 'path': path, 'pinned': True} for n, path in enumerate(stored_paths)]
    agent_meta.clear()
    agent_meta['assets'] = {'files': pinned}
    return chatbot_runtime.bot_doc_files(BOT)


def resolves_to_schedule(label, stored_path):
    resolved = resolve_documents(stored_path)
    check(label, resolved == (SCHEDULE,), resolved)


from_ceiling = BRAIN_FROM_DRIVE + SCHEDULE
resolves_to_schedule(
    'a path from the drive (the browse ceiling) finds the file in the brain', from_ceiling
)
resolves_to_schedule('a path from the brain still works', SCHEDULE)
resolves_to_schedule('Windows separators', from_ceiling.replace('/', '\\'))
resolves_to_schedule('an absolute path inside the brain', str(BRAIN / SCHEDULE))
resolves_to_schedule(
    "a brain copied to another place: the part after the brain's folder name",
    'old laptop/brains/Brain Default/' + SCHEDULE,
)
other_form = unicodedata.normalize('NFD', 'Dự án web/naota/brains/brain default/') + SCHEDULE
check(
    'the brain folder name in another Unicode form or case',
    resolve_documents(other_form) == (SCHEDULE,),
)
check(
    'several documents keep their order',
    resolve_documents(from_ceiling, PRICE_LIST) == (SCHEDULE, PRICE_LIST),
)

escapes = resolve_documents(
    'Brain Default/../../secret.md',
    '../secret.md',
    'dự án web/naota/brains/Other Brain/note.md',
    'Brain Default/../Other Brain/note.md',
    str(DRIVE / 'secret.md'),
)


def stays_inside_without_a_file(relative):
    target = BRAIN / relative
    return BRAIN in target.resolve().parents and not target.is_file()


# Whatever comes back stays inside the brain and points at no file there: the outside files are
# never reached.
check(
    "nothing outside the bot's brain gets in",
    all(stays_inside_without_a_file(path) for path in escapes),
    escapes,
)
gone = resolve_documents(BRAIN_FROM_DRIVE + 'wiki/gone.md')
check(
    'a file that is gone stays a path that leads nowhere (as before)',
    all(not (BRAIN / path).is_file() for path in gone),
    gone,
)

# End to end: the bot's search now reaches the pinned schedule.
QUESTION = 'lịch học lớp BKE học phí bao nhiêu'
chatbot_grounding.xoa_cache()
found = chatbot_grounding.thu_thap(BRAIN, QUESTION, files=resolve_documents(from_ceiling))
check(
    "the bot's search finds the schedule and price",
    found.get('co') and found.get('nguon') == [SCHEDULE],
    found,
)
chatbot_grounding.xoa_cache()
# What the bot was handed before the fix: the stored path as is.
unfixed = chatbot_grounding.thu_thap(BRAIN, QUESTION, files=(from_ceiling,))
check(
    'CANARY: read from the brain root, the stored path found nothing',
    not unfixed.get('co'),
    unfixed,
)

own_source = open(__file__, encoding='utf-8').read()
check(
    'no em dash or en dash',
    not any(dash in own_source for dash in (chr(0x2014), chr(0x2013))),
)

print()
if failed:
    print(f'{len(failed)} FAIL: ' + ', '.join(failed))
    sys.exit(1)
print('ALL PASS')
