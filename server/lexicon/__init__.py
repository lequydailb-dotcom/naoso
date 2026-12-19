"""Per-language word sets for Naota's GATES, replacing regexes that hard-coded Vietnamese.

Why this layer exists. More than ten spots in Naota behaved differently depending on whether the
user typed Vietnamese: the token-saving fast path, the one-step read-only gate, the false-action
catcher, the empty-promise detector, the memory trigger, the stuck-bot detector. Each one was an
`re.compile` full of unaccented Vietnamese keywords.

**The danger is NOT a language with no word set; it is a language with HALF a word set.**
Measured on the real code before the change:

    "tóm tắt đơn hàng"    -> correctly blocked (the `don hang` pattern matches)
    "summarize my orders" -> SLIPPED through the fast path: `summarize` matched ALLOW while the
                             English DENY had no "orders". The user got an INVENTED answer about
                             their own orders.
    "สรุปยอดขายวันนี้"     -> matches nothing -> `intent_uncertain` -> full path, SAFE

Thai was safe because it matched nothing at all; English was dangerous because it matched half.
The lesson: **half a word set is worse than none**, so either make it complete or switch the
optimisation off for that language.

How a missing set degrades (spec section 4.3) depends on the KIND of gate, not on one rule:

  WIDENS RIGHTS  (fast path, one-step read only) -> no lexicon means REFUSE and take the full
                                                    path. The cost is tokens, never correctness.
  CATCHES FAULTS (false action, promise)         -> no lexicon must NOT quietly pass; it is
                                                    marked `unverified` so the trace shows it.
  PRESENTATION   (sentence split, cron wording)  -> a rough fallback, nobody gets hurt.

One line to remember: **a missing word set makes Naota COST MORE, never makes it LOOSER.**

Adding a language: add `lexicon/<code>.py` declaring every name in `BAT_BUOC`. A missing name
fails loudly at load time instead of breaking silently halfway through a run."""

import importlib
from contextlib import suppress
from types import ModuleType

# The sets EVERY lexicon must declare. Named after their MEANING rather than their caller, so one
# set can serve several gates and survive a refactor of the call sites.
BAT_BUOC: tuple[str, ...] = (
    'DENY',  # fast path: the question is NOT self-contained (needs a tool, live data)
    'ALLOW',  # fast path: the question is self-contained (explaining, writing, arithmetic)
    'WRITE_INTENT',  # intends to WRITE or act on the outside world
    'STATE_REF',  # refers to earlier state or context
    'FALSE_ACTION',  # the assistant CLAIMS it finished an action
    'ACTION_VERBS',  # action verbs (shared with FALSE_ACTION)
    'QUANTITATIVE',  # the answer carries a number with a unit
    'CAPABILITY_DENIAL',  # the assistant claims it "has no tool"
    'PROMISE',  # promises to report back later
    'REMEMBER',  # the user says "remember this"
    'DENSE',  # a chat turn worth distilling into knowledge
    'STUCK',  # a chatbot admitting it is stuck
    'MEMORY_CLAIM',  # the assistant CLAIMS it remembered, forgot or recalled (memory_receipt)
)

# Language code -> its loaded module, or None once it is known to have no (complete) lexicon.
_loaded: dict[str, ModuleType | None] = {}


def _require_complete(module: ModuleType, code: str) -> None:
    missing = [name for name in BAT_BUOC if not hasattr(module, name)]
    if not missing:
        return
    problem = (
        f'lexicon/{code}.py thiếu {", ".join(missing)}. Mọi lexicon phải khai ĐỦ '
        f'{len(BAT_BUOC)} tập, nếu không thì cổng nào dùng tập thiếu sẽ hỏng trong im lặng.'
    )
    raise ImportError(problem)


def _load(code: str) -> ModuleType | None:
    found = None
    # No file, or a file that misses a set: either way this language has no usable lexicon.
    with suppress(ImportError):
        candidate = importlib.import_module('lexicon.' + code)
        _require_complete(candidate, code)
        found = candidate
    return found


def get(code: str) -> ModuleType | None:
    """The lexicon module for a language, or None when there is none yet.

    None is a VALID answer, and the caller MUST handle it by the degradation rules at the top of
    this file, never treat it as "fall back to Vietnamese for now"."""
    key = str(code or '').strip().lower()
    if not key:
        return None
    if key not in _loaded:
        _loaded[key] = _load(key)
    return _loaded[key]


def co(code: str | None) -> bool:
    """True when the language has a complete lexicon."""
    return isinstance(get(code), ModuleType)


def ma_list() -> tuple[str, ...]:
    """Languages that HAVE a word set. The folder is scanned rather than listed by hand, so
    dropping in a file is enough, as promised by "a new language is just new data"."""
    import pathlib

    here = pathlib.Path(__file__).parent
    names = (path.stem for path in sorted(here.glob('*.py')))
    return tuple(name for name in names if not name.startswith('_') and co(name))
