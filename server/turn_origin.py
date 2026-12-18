"""Flag telling whether the chat turn now running was started by Naota or by the owner.

Naota opens some turns on its own: the continuation once a background job finishes (GitHub fix
rounds count), a retry when the plan quota resets, a resume after the server restarts. learn.py
still records those turns with the conversation, but they must not kick off a learning batch or
reset the owner's activity clock; only a real message from the owner may do either.

Kept apart from main.py and limited to the standard library because the turn-opening code is
exercised alone in tests (without main's globals) and imports this module lazily.
"""

from __future__ import annotations

from contextvars import ContextVar

# False by default: a turn counts as the owner's unless the opener sets this to True.
SELF_STARTED_TURN: ContextVar[bool] = ContextVar('naota_self_started_turn', default=False)
