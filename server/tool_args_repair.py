"""Parse the tool-call arguments an API model sends, repairing the small JSON slips some models make.

Models behind OpenAI-compatible APIs (DeepSeek, Groq, Ollama, OpenRouter relays) sometimes send the
`arguments` string with a dropped comma, a trailing comma or a raw newline inside a string. Before this
module the tool loop answered every such slip by running the tool with NO arguments at all, so a
"send this message" or "write this file" call ran empty and the model never learned why.

Only content-complete repairs are made here (control chars, dropped separators, trailing commas).
Truncated arguments are deliberately NOT closed: running a call cut off mid-stream would run it with
half of what the model meant. Those, and anything else that cannot be repaired, come back as an error
the tool loop hands to the model instead of running the tool, so the model resends the call.
"""
# Adapted from Hermes Agent (MIT, Nous Research): agent/message_sanitization.py
import json
import re

from secret_redact import redact_secrets

# How much of a broken payload is echoed back to the model so it can see what went wrong.
ECHO_LIMIT = 400

_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def _insert_missing_commas(raw: str) -> str:
    """Insert a comma exactly where the JSON parser reports one missing ("Expecting ',' delimiter").

    Parser-guided and bounded by insertions, scaled to the text length and capped, so a hostile blob
    cannot spin the loop. Returns `raw` unchanged when the parser reports any other problem; the
    caller accepts the result only if it parses."""
    text = raw
    budget = min(1 + len(raw) // 4, 10_000)
    while budget > 0:
        budget -= 1
        try:
            json.loads(text, strict=False)
            return text
        except json.JSONDecodeError as e:
            if e.msg != "Expecting ',' delimiter" or e.pos is None or e.pos > len(text):
                return raw
            text = text[:e.pos] + "," + text[e.pos:]
    return raw


def _parse_repaired(stripped: str):
    """(ok, value) after trying the plain parse and then the content-complete repairs."""
    try:
        return True, json.loads(stripped, strict=False)
    except (json.JSONDecodeError, ValueError):
        pass
    no_trailing = _TRAILING_COMMA_RE.sub(r"\1", stripped)
    for candidate in (no_trailing, _insert_missing_commas(stripped), _insert_missing_commas(no_trailing)):
        if candidate == stripped:
            continue
        try:
            return True, json.loads(candidate, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
    return False, None


def parse_tool_arguments(raw):
    """Read one tool call's arguments.

    Returns `(args, error)`:
      - `(dict, None)` when the arguments are usable (already a dict, empty, valid or repaired JSON);
      - `(None, message)` when they are not; the tool must NOT run and `message` goes back to the
        model as that call's result so it resends a corrected call.
    """
    if isinstance(raw, dict):
        return raw, None
    if raw is None:
        return {}, None
    if not isinstance(raw, str):
        return None, _error_message(repr(raw), "the arguments were not a JSON object")
    stripped = raw.strip()
    if not stripped or stripped == "None":
        return {}, None
    ok, value = _parse_repaired(stripped)
    if not ok:
        return None, _error_message(stripped, "the arguments were not valid JSON (cut off or malformed)")
    if not isinstance(value, dict):
        return None, _error_message(stripped, "the arguments were not a JSON object")
    return value, None


def wire_arguments(raw, args) -> str:
    """The arguments string to keep in the conversation history for the next request.

    A string that is already valid JSON is kept byte for byte (the prompt cache depends on it). A
    malformed one would make strict APIs reject the whole next request, so it is replaced by the
    repaired object re-serialised, or "{}" for a call that was refused."""
    if isinstance(raw, str):
        try:
            json.loads(raw)
            return raw
        except (json.JSONDecodeError, ValueError):
            pass
    return json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False)


def _error_message(received: str, reason: str) -> str:
    """The tool result a model gets for a call whose arguments could not be read.

    The echo is bounded and passed through secret redaction: a broken payload carrying a key must not
    round-trip it into the conversation."""
    snippet = received if len(received) <= ECHO_LIMIT else received[:ECHO_LIMIT] + "..."
    return (f"ERROR: the tool was NOT run because {reason}. Received: {redact_secrets(snippet)}\n"
            "Send the call again with complete, valid JSON arguments.")
