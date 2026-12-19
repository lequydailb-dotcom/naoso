"""Match chats to projects: suggest a project, assign one when asked, and assign by itself when sure.

`sessions.project_id` used to be settable only from the dashboard, and nothing in a project said which
chats were its own. Here every chat of a brain that sits in no project is scored against each project of
the same brain.

    project words   name, instructions, notes (a "term" note is a keyword chosen by the owner or Naota),
                    names of its files and links, titles and first messages of chats already inside it;
    chat words      title, first user message, the first few messages.

Words are folded (accents off, lowercase) and stop words dropped by agent_judge.tokens. A word several
projects share is worth little, a word only one project has is worth its full weight. The leader then
gets a tier:

    sure    well ahead: at least SURE_MIN points, SURE_RATIO times the runner-up, SURE_WORDS shared words
            or more, one of them strong (the project's name, a keyword, a title of one of its chats). Only
            this tier may assign by itself. Words that come from instructions or notes alone ("customer",
            "delivery") appear in too many chats, so they can only reach "maybe";
    maybe   some evidence (MAYBE_MIN): offered as a suggestion, never applied by itself;
    none    nothing worth saying.

Limits: same brain only, chats in no project only unless the owner forces a move, no project is ever
created. Each assignment is appended to ASSIGN_LOG together with the project it replaced, so it can be
undone.
"""

from __future__ import annotations

import collections
import contextlib
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import agent_judge
import config as cfgmod
import localefmt

SURE_MIN = 6.0
SURE_RATIO = 2.0
SURE_WORDS = 2
# A project word at least this heavy (name, keyword, title of one of its chats) is real evidence.
STRONG = 2.0
MAYBE_MIN = 2.5
# How much of a chat is read for its words.
CHAT_MSGS = 6
CHAT_MSG_CHARS = 600
# Chats already inside a project that teach the project its words.
PROJECT_CHATS = 30
# Unassigned chats looked at by one suggestion request.
SCAN_MAX = 200
# A chat longer than this is left alone by the automatic pass.
AUTO_MAX_MSGS = 24
ASSIGN_LOG = 'project_assign_log.jsonl'
SEEN_FILE = 'project_match_seen.json'
SEEN_MAX = 2000

# Weight of a word by where it was found in the project ...
_IN_NAME = 3.0
_IN_KEYWORD = 2.5
_IN_FILE = 1.5
_IN_CHAT_TITLE = 2.0
_IN_TEXT = 1.0
# ... and where it was found in the chat.
_CHAT_TITLE = 3.0
_CHAT_FIRST = 2.0
_CHAT_BODY = 1.0

_KEPT_ACTS = ('moved', 'suggest')

_file_lock = threading.Lock()


def words(text: Any) -> set[str]:
    """The folded, stop-word-free words of `text` (agent_judge.tokens)."""
    return agent_judge.tokens(text)


def _raise_to(terms: dict[str, float], text: Any, weight: float) -> None:
    """Give each word of `text` at least `weight`; a word keeps its heaviest source."""
    for word in words(text):
        if weight > terms.get(word, 0.0):
            terms[word] = weight


def project_terms(store, project: dict) -> dict[str, float]:
    """word -> weight for one project."""
    terms: dict[str, float] = {}
    _raise_to(terms, project.get('name'), _IN_NAME)
    detail = store.get_project_full(project['id']) or {}
    _raise_to(terms, detail.get('instructions'), _IN_TEXT)
    for note in detail.get('notes') or []:
        weight = _IN_KEYWORD if note.get('kind') == 'term' else _IN_TEXT
        _raise_to(terms, note.get('text'), weight)
    for entry in detail.get('files') or []:
        stem = Path(str(entry.get('path') or '')).stem
        _raise_to(terms, f'{entry.get("name") or ""} {stem}', _IN_FILE)
        _raise_to(terms, entry.get('description'), _IN_TEXT)
    for link in detail.get('links') or []:
        _raise_to(terms, str(link.get('label') or ''), _IN_FILE)
        _raise_to(terms, link.get('description'), _IN_TEXT)
    # Unreadable chats leave the project with its own words.
    with contextlib.suppress(Exception):
        member_chats = store.list_sessions(limit=PROJECT_CHATS, project=project['id'])
        for chat in member_chats:
            _raise_to(terms, chat.get('title'), _IN_CHAT_TITLE)
            _raise_to(terms, chat.get('preview'), _IN_TEXT)
    return terms


def _clip(message: dict) -> str:
    return str(message.get('content') or '')[:CHAT_MSG_CHARS]


def chat_fields(store, session: dict) -> list[tuple]:
    """[(words, weight)] of one chat: its title, its first user message, its first few messages."""
    fields = [(words(session.get('title')), _CHAT_TITLE)]
    try:
        opening = store.get_messages(session['id'])[:CHAT_MSGS]
    except Exception:  # noqa: BLE001
        opening = []
    first_user = next((m for m in opening if m.get('role') == 'user'), None)
    if first_user is not None:
        fields.append((words(_clip(first_user)), _CHAT_FIRST))
    fields.append((words(' '.join(_clip(m) for m in opening[1:])), _CHAT_BODY))
    return fields


def _spread(profiles: dict[str, dict[str, float]]) -> dict[str, int]:
    """word -> how many projects use it."""
    reach = collections.Counter(word for terms in profiles.values() for word in terms)
    return dict(reach)


def score_chat(
    fields: list[tuple], profiles: dict[str, dict[str, float]], df: dict[str, int]
) -> list[dict]:
    """[{pid, score, shared, n, strong}] best first. A word found in k projects counts 1/k."""
    results = []
    for pid, project_words in profiles.items():
        points = 0.0
        per_word: dict[str, float] = {}
        for found, chat_weight in fields:
            for word in found & project_words.keys():
                gain = chat_weight * project_words[word] / max(1, df.get(word, 1))
                points += gain
                per_word[word] = per_word.get(word, 0.0) + gain
        if points <= 0:
            continue
        strong = [w for w in per_word if project_words[w] >= STRONG and df.get(w, 1) == 1]
        results.append(
            {
                'pid': pid,
                'score': round(points, 2),
                'shared': sorted(per_word, key=lambda w: -per_word[w])[:5],
                'n': len(per_word),
                'strong': len(strong),
            }
        )
    results.sort(key=lambda row: -row['score'])
    return results


def tier(ranked: list[dict]) -> str:
    """'sure', 'maybe' or 'none' for the leader of `ranked`."""
    leader = ranked[0] if ranked else None
    if leader is None:
        return 'none'
    runner_up = ranked[1]['score'] if len(ranked) > 1 else 0.0
    clearly_ahead = leader['score'] >= SURE_MIN and leader['score'] >= SURE_RATIO * runner_up
    enough_words = leader['n'] >= SURE_WORDS and leader.get('strong', 0) >= 1
    if clearly_ahead and enough_words:
        return 'sure'
    if leader['score'] >= MAYBE_MIN:
        return 'maybe'
    return 'none'


def brain_projects(store, root: str, same_root: Callable[[Any, str], bool]) -> list[dict]:
    return [project for project in store.list_projects() if same_root(project.get('brain'), root)]


def judge(
    store,
    session: dict,
    projects: list[dict],
    profiles: dict[str, dict[str, float] | None] = None,
) -> dict:
    """{tier, project, score, reason, runner_up} of one chat against these projects."""
    known = profiles
    if known is None:
        known = {project['id']: project_terms(store, project) for project in projects}
    standings = score_chat(chat_fields(store, session), known, _spread(known))
    verdict = tier(standings)
    if verdict == 'none':
        return {'tier': 'none'}
    leader = standings[0]
    winner = next(project for project in projects if project['id'] == leader['pid'])
    return {
        'tier': verdict,
        'project': winner,
        'score': leader['score'],
        'reason': ', '.join(leader['shared']),
        'runner_up': standings[1]['score'] if len(standings) > 1 else 0.0,
    }


def suggest(
    store,
    root: str,
    same_root: Callable[[Any, str], bool],
    project_id: str = '',
    limit: int = 20,
    skip: Any = None,
) -> list[dict]:
    """Chats of this brain in no project, each with the project that fits it, best first. Read only."""
    projects = brain_projects(store, root, same_root)
    if not projects:
        return []
    profiles = {project['id']: project_terms(store, project) for project in projects}
    excluded = set(skip or ())
    picks = []
    for chat in store.list_sessions(limit=SCAN_MAX, project='none'):
        if chat['id'] in excluded or not same_root(chat.get('brain'), root):
            continue
        verdict = judge(store, chat, projects, profiles)
        if verdict['tier'] == 'none':
            continue
        target = verdict['project']
        if project_id and target['id'] != project_id:
            continue
        picks.append(
            {
                'session_id': chat['id'],
                'title': chat.get('title') or '',
                'project_id': target['id'],
                'project': target['name'],
                'score': verdict['score'],
                'tier': verdict['tier'],
                'reason': verdict['reason'],
            }
        )
    picks.sort(key=lambda row: (row['tier'] != 'sure', -row['score']))
    cap = min(int(limit or 20), 100)
    return picks[: max(1, cap)]


def _state_path(name: str) -> Path:
    return Path(cfgmod.STATE_DIR) / name


def _append_log(entry: dict) -> None:
    line = json.dumps(entry, ensure_ascii=False) + '\n'
    # A log that cannot be written must not undo an assignment that was saved.
    with contextlib.suppress(OSError), _file_lock:
        with _state_path(ASSIGN_LOG).open('a', encoding='utf-8') as handle:
            handle.write(line)


def assign(
    store,
    root: str,
    same_root: Callable[[Any, str], bool],
    session_id: str,
    project: dict | None,
    force: bool = False,
    by: str = 'owner',
    reason: str = '',
) -> dict:
    """Put a chat into `project` (None takes it out of any). Gives {ok, error?, before}.

    Only a chat of this brain qualifies, and a chat already in another project moves only with `force`
    (the owner named the move)."""
    chat = store.get_session(session_id) if session_id else None
    if not chat:
        return {'ok': False, 'error': 'no such chat'}
    if not same_root(chat.get('brain'), root):
        return {'ok': False, 'error': 'the chat belongs to another brain'}
    current = str(chat.get('project_id') or '')
    wanted = str((project or {}).get('id') or '')
    if current == wanted:
        return {'ok': True, 'before': current, 'unchanged': True}
    if current and wanted and not force:
        return {'ok': False, 'error': 'already in another project', 'before': current}
    if not store.set_project(session_id, wanted):
        return {'ok': False, 'error': 'could not save'}
    _append_log(
        {
            'at': int(time.time()),
            'session_id': session_id,
            'from': current,
            'to': wanted,
            'by': by,
            'reason': reason[:200],
        }
    )
    return {'ok': True, 'before': current}


def auto_on(settings: dict | None = None) -> bool:
    """The Settings switch `chat.auto_project`; off unless the owner turned it on."""
    current = cfgmod.read_settings() if settings is None else settings
    return (current.get('chat') or {}).get('auto_project', False) is True


def _load_seen() -> dict[str, int]:
    """session id -> when the automatic pass last spoke about it."""
    try:
        data = json.loads(_state_path(SEEN_FILE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = None
    return data if isinstance(data, dict) else {}


def _remember_told(session_id: str) -> None:
    with _file_lock:
        seen = _load_seen()
        seen[session_id] = int(time.time())
        if len(seen) > SEEN_MAX:
            # Forget the oldest entries first.
            newest = sorted(seen.items(), key=lambda pair: pair[1])[-SEEN_MAX:]
            seen = dict(newest)
        with contextlib.suppress(OSError):
            _state_path(SEEN_FILE).write_text(json.dumps(seen), encoding='utf-8')


def after_turn(
    store,
    root: str,
    same_root: Callable[[Any, str], bool],
    session_id: str,
    settings: dict | None = None,
) -> list[dict]:
    """The automatic pass after a chat turn: change_receipt-shaped items, or [].

    With the switch on, a chat in no project is assigned when the match is sure and gets one suggestion
    when it is only likely. Every chat hears about it once, and a long chat is left alone."""
    chat = store.get_session(session_id) if auto_on(settings) else None
    if not chat or chat.get('project_id'):
        return []
    if int(chat.get('msg_count') or 0) > AUTO_MAX_MSGS or session_id in _load_seen():
        return []
    projects = brain_projects(store, root, same_root)
    if not projects:
        return []
    verdict = judge(store, chat, projects)
    if verdict['tier'] == 'none':
        return []
    target = verdict['project']
    act = 'suggest'
    if verdict['tier'] == 'sure':
        moved = assign(
            store, root, same_root, session_id, target, by='auto', reason=verdict['reason']
        )
        if not moved.get('ok'):
            return []
        act = 'moved'
    _remember_told(session_id)
    return [
        {
            'kind': 'chat_project',
            'id': session_id,
            'pid': target['id'],
            'title': target['name'],
            'act': act,
        }
    ]


def receipt_block(items: list[dict], brain_key: str) -> str:
    """The hidden NAOTA_DOI block for these items; dashboard/chat-doi.js draws it with Undo or "Add to project"."""
    trimmed = []
    for entry in items:
        act = entry['act'] if entry.get('act') in _KEPT_ACTS else 'suggest'
        trimmed.append(
            {
                'kind': 'chat_project',
                'id': str(entry['id'])[:120],
                'pid': str(entry.get('pid') or '')[:64],
                'title': str(entry.get('title') or '')[:120],
                'act': act,
            }
        )
    payload = json.dumps({'brain': str(brain_key or ''), 'items': trimmed}, ensure_ascii=False)
    # A literal "-->" inside the data would end the HTML comment early.
    return '<!-- NAOTA_DOI: ' + payload.replace('-->', '- ->') + ' -->'


def receipt_text(items: list[dict]) -> str:
    """One line for the chat about the first item."""
    title = items[0]['title']
    if items[0].get('act') == 'moved':
        return localefmt.chu(
            f'Đã xếp chat này vào dự án {title}.', f'Added this chat to the project {title}.'
        )
    return localefmt.chu(
        f'Chat này có thể thuộc dự án {title}.', f'This chat may belong to the project {title}.'
    )
