"""Put a copy of docker/guard.py inside the `guard` service of each compose file that runs it.

    python tools/sync_guard.py            refresh the inline copies
    python tools/sync_guard.py --check    exit 1 if a copy is out of date
                                          (tests/python/test_update_guard.py)

Why inline: on Hostinger the owner pastes ONE compose URL and nothing else gets to the server, so
the guard's code must ride inside the compose file, just like the gateway's script. docker/guard.py
remains the single place to edit, which lets the tests import and exercise it.

Why a COMPACT copy (no docstrings, comments or blank lines, two-space indent): hPanel's compose
editor will not deploy more than 32,768 characters, and the full copy pushed
docker-compose.hostinger.yml over that (owner report 2026-11-14: Deploy refused even for a one-line
edit). The explanations live on in docker/guard.py; tests/python/test_update_guard.py proves the
compact copy is the same program and tests/python/test_hostinger_compose_size.py keeps the file
below the limit."""

import ast
import io
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'docker' / 'guard.py'
COMPOSE_FILES = ('docker-compose.yml', 'docker-compose.hostinger.yml')
# The guard service's `command` holds just the script, as a YAML literal block.
OPENER = '    entrypoint: ["python", "-u", "-c"]\n    command:\n      - |\n'
INDENT = 8 * ' '

_DOC_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _docstring_node(owner):
    head = owner.body[0] if owner.body else None
    is_text = (
        isinstance(head, ast.Expr)
        and isinstance(head.value, ast.Constant)
        and isinstance(head.value.value, str)
    )
    return head if is_text else None


def _docstring_lines(script: str) -> set:
    """Line numbers covered by the docstrings of the module, its classes and its functions."""
    covered: set = set()
    owners = (node for node in ast.walk(ast.parse(script)) if isinstance(node, _DOC_OWNERS))
    for owner in owners:
        doc = _docstring_node(owner)
        if doc is not None:
            covered.update(range(doc.lineno, doc.end_lineno + 1))
    return covered


def _comment_columns(script: str) -> dict:
    """Line number -> column where that line's comment starts."""
    tokens = tokenize.generate_tokens(io.StringIO(script).readline)
    return {token.start[0]: token.start[1] for token in tokens if token.type == tokenize.COMMENT}


def compact(script: str) -> str:
    """The same program minus docstrings, comments and blank lines, its indent cut in half."""
    cut_at = _comment_columns(script)
    skipped = _docstring_lines(script)
    kept = []
    for lineno, raw in enumerate(script.splitlines(), start=1):
        code = '' if lineno in skipped else raw[: cut_at.get(lineno, len(raw))].rstrip()
        if code:
            stripped = code.lstrip(' ')
            depth = (len(code) - len(stripped)) // 2
            kept.append(' ' * depth + stripped)
    return '\n'.join(kept) + '\n'


def _inline_copy() -> str:
    script = SOURCE.read_text(encoding='utf-8')
    if '$' in script:
        raise SystemExit(
            "docker/guard.py must not contain '$': compose would read it as a variable"
        )
    lines = compact(script).splitlines(keepends=True)
    return ''.join(f'{INDENT}{line}' for line in lines)


def _block_length(rest: str) -> int:
    """Characters of the literal block: it goes on while lines are blank or indented under `- |`."""
    length = 0
    for line in rest.splitlines(keepends=True):
        ends_block = bool(line.strip()) and not line.startswith(INDENT)
        if ends_block:
            return length
        length += len(line)
    return length


def synced(text: str, name: str) -> str:
    first = text.find(OPENER)
    if first == -1 or text.find(OPENER, first + 1) != -1:
        raise SystemExit(f'{name}: expected exactly one guard service command block')
    begin = first + len(OPENER)
    finish = begin + _block_length(text[begin:])
    old_block = text[begin:finish]
    # The blank lines closing the block keep it apart from the next section, so they stay put.
    if old_block.strip():
        tail = old_block[len(old_block.rstrip('\n')) + 1 :]
    else:
        tail = old_block
    return ''.join((text[:begin], _inline_copy(), tail, text[finish:]))


def main() -> int:
    only_check = '--check' in sys.argv[1:]
    outdated = []
    for compose_name in COMPOSE_FILES:
        target = ROOT / compose_name
        current = target.read_text(encoding='utf-8')
        fresh = synced(current, compose_name)
        if fresh == current:
            continue
        outdated.append(compose_name)
        if not only_check:
            target.write_text(fresh, encoding='utf-8')
    listed = ', '.join(outdated)
    if only_check and outdated:
        print(f'guard script differs in: {listed}. Run: python tools/sync_guard.py')
        status = 1
    elif outdated:
        print('updated: ' + listed)
        status = 0
    else:
        print('guard script in sync')
        status = 0
    return status


if __name__ == '__main__':
    raise SystemExit(main())
