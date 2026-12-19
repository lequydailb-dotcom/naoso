"""Keep a model's "about to check" line out of a customer's reply.

Models like to open a turn by announcing the work ("Để em kiểm tra lịch còn trống ạ."), run a
tool, and only then answer. Claude Code, Grok Build and Antigravity stream every text block of
the turn and the customer bot concatenated them, so customers received the announcement stuck
to the real answer. Codex had the same problem and its own fix (`claude_cli.codex_answer_text`);
this module applies that rule to the engines that do not emit Codex messages.

Rule: a short block of text that a tool call follows within the same turn is a lead-in and is
dropped. Longer text before a tool call may be real content and stays. If lead-ins are all the
turn produced, everything is kept, because an answer with a lead-in beats an empty reply.

Only customer bots apply this; the owner's chat shows the whole text exactly as streamed."""

# Must equal `claude_cli.CODEX_LEAD_IN_MAX`; tests/python/test_bot_tool_lead_in.py checks it.
LEAD_IN_MAX = 280


class TurnText:
    """Collects a turn's streamed text in blocks, starting a new block after each tool call."""

    def __init__(self):
        self._blocks: list[str] = []
        # Blocks with an index below this were followed by a tool call.
        self._before_tool = 0
        self._open = False

    def add(self, chunk: str) -> None:
        """Append streamed text to the current block, opening one if a tool call just ran."""
        if chunk and self._open:
            self._blocks[-1] += chunk
        elif chunk:
            self._blocks.append(chunk)
            self._open = True

    def step(self):
        """Note a tool call: everything collected so far now precedes a step."""
        self._before_tool = len(self._blocks)
        self._open = False

    def whole(self) -> str:
        return ''.join(self._blocks)

    def _is_lead_in(self, index: int) -> bool:
        return index < self._before_tool and len(self._blocks[index].strip()) <= LEAD_IN_MAX

    def answer(self, final: str | None = None) -> str:
        """Text to send a customer, with lead-ins removed.

        `final` is the engine's own end-of-turn answer when it reports one. Grok Build and
        Antigravity assemble it from the same pieces (maybe plus an appended warning), so the
        same cut is applied to it. Any other `final`, such as Claude Code's result that holds
        only its last message, is returned untouched."""
        kept = [block for index, block in enumerate(self._blocks) if not self._is_lead_in(index)]
        trimmed = ''.join(kept).strip()
        nothing_cut = len(kept) == len(self._blocks)
        if nothing_cut or not trimmed:
            return final if final is not None else self.whole()
        return trimmed if final is None else self._graft(trimmed, final)

    def _graft(self, trimmed: str, final: str) -> str:
        """Carry anything the engine appended after the streamed text (a warning) onto `trimmed`."""
        streamed = self.whole().strip()
        if final.startswith(streamed):
            return trimmed + final[len(streamed) :]
        return final
