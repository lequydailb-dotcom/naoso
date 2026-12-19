"""Where a Coding session works and what it may do, for engines without native file tools.

The Coding page points a CLI engine at the repo by changing its `cwd` (`main._cwd_luot_chat`).
That only helps engines whose own file tools follow `cwd`. API engines read and write through
`mcp_hub`, whose `vault_root` is always the brain, so without this module such an engine sitting
in a Coding session could not open a single file of the repo (`_builtin_tools._read` refuses
anything outside the vault).

This module gathers that context in one place, so the hub and the coding tools ask the same
source instead of each querying `coding_store` its own way.

Deliberate limits:
- Empty is normal. An ordinary chat has no coding binding, `workspace_root` is '' and nothing
  changes for it.
- The context comes from the store, not from the channel name. The repo may have been removed
  from the list or the worktree deleted by hand; reading `coding_store` turns both into ''.
- Only the root of the FILE tools moves. MCP, cron and reminders keep pointing at the brain,
  because they belong to the user's brain, not to the source tree that happens to be open."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import coding_store

# Permission levels, spelled exactly as `coding_store` spells them.
SUGGEST = 'suggest'
AUTO = 'auto'
FULL = 'full'

_CAN_ACT = frozenset({AUTO, FULL})


def _has_root(ctx) -> bool:
    return bool(ctx.workspace_root)


def _may_act(ctx) -> bool:
    return ctx.permission_mode in _CAN_ACT


def _ask_store(fallback, getter, *args):
    """Call one `coding_store` reader; a broken store gives `fallback` instead of an error."""
    try:
        return getter(*args)
    except Exception:
        return fallback


def _bound_folders(session_id: str) -> list:
    """Resolved paths of every folder bound to the session that still exists on disk."""
    found = []
    for row in coding_store.thu_muc_cua_phien(session_id) or []:
        entry = row or {}
        path = str(entry.get('lam_viec') or entry.get('duong_dan') or '')
        if path and Path(path).is_dir():
            found.append(str(Path(path).resolve()))
    return found


@dataclasses.dataclass(frozen=True)
class CodingToolContext:
    """The working folders and permission level of one session ('' root: not a coding session)."""

    session_id: str = ''
    workspace_root: str = ''
    # Every folder bound to the session, main one first. A CLI engine can only stand in the main
    # one (a process has one `cwd`), but the hub stands nowhere, so it serves the whole list and
    # the engine can read every folder the Coding page said belongs to this job.
    workspace_roots: tuple[str, ...] = ()
    permission_mode: str = FULL
    repo_id: str = ''
    branch: str = ''
    worktree: str = ''
    is_git_repo: bool = False
    # Where a finished background terminal job reports: 'web:<session>' on the dashboard, a chat
    # id on Telegram. Empty means the terminal derives 'web:<session_id>' itself.
    chat_id: str = ''

    # Plain properties built from module helpers: writing and running commands share one rule
    # ('suggest' does neither), so they share one function.
    active = property(_has_root, doc='True when the session has a real working folder.')
    cho_ghi = property(_may_act, doc="Whether files may be written ('suggest' is read only).")
    cho_chay_lenh = property(_may_act, doc="Whether commands may run ('suggest' may not).")

    @classmethod
    def from_session(cls, session_id: str) -> 'CodingToolContext':
        """Build from `coding_store`; empty outside a coding session, and on any store error."""
        # A chat must not die because the repo list is damaged, hence `_ask_store` everywhere.
        session = str(session_id or '').strip()
        cwd = _ask_store('', coding_store.cwd_cua_phien, session) if session else ''
        return _context_from_store(session, cwd) if cwd else cls()

    def mo_ta(self) -> str:
        """One line for the prompt, '' outside a coding session."""
        # Kept short on purpose: an engine with no system role carries this inside the first
        # message, where it competes for room with NAOTA's own system prompt.
        main_root = self.workspace_root
        if not main_root:
            return ''
        others = [root for root in self.workspace_roots if root != main_root]
        optional = (
            'thư mục khác cũng thuộc việc này: ' + ', '.join(others) if others else '',
            'nhánh ' + self.branch if self.branch else '',
            'đang ở worktree riêng' if self.worktree else '',
        )
        parts = ['Thư mục làm việc: ' + main_root, *filter(None, optional)]
        parts.append('mức quyền ' + self.permission_mode)
        return '. '.join(parts) + '.'


def _context_from_store(session: str, cwd) -> CodingToolContext:
    """The full context of a session whose working folder is `cwd`."""
    binding = _ask_store({}, coding_store.rang_buoc, session) or {}
    level = _ask_store(FULL, coding_store.muc_quyen_cua_phien, session) or FULL
    main_root = str(Path(cwd).resolve())
    # The main folder leads even when `cwd` is a worktree outside the folder list, and it is
    # not repeated when the list also holds it.
    bound = _ask_store([], _bound_folders, session)
    extra = [path for path in bound if path != main_root]
    return CodingToolContext(
        session_id=session,
        workspace_root=main_root,
        workspace_roots=(main_root, *extra),
        permission_mode=str(level).strip().lower() or FULL,
        repo_id=str(binding.get('thu_muc') or ''),
        branch=str(binding.get('nhanh') or ''),
        worktree=str(binding.get('worktree') or ''),
        is_git_repo=bool(_ask_store(False, coding_store.la_git, cwd)),
    )


def for_session(sid: str) -> CodingToolContext:
    """Shorthand for `CodingToolContext.from_session`."""
    return CodingToolContext.from_session(sid)


def workspace_root_cua_phien(sid: str) -> str | None:
    """The session's main working folder, or None, for callers that need a single path."""
    return for_session(sid).workspace_root or None


# This, not `workspace_root_cua_phien`, is what the hub wants: it runs no process, so it can
# serve the whole list.
def goc_file_cua_phien(sid: str) -> tuple[str, ...]:
    """Every root the session's file tools may touch; () when it is not a coding session."""
    return for_session(sid).workspace_roots
