"""The read-only document tools of a dedicated bot set to the "read_docs" level.

Where this level sits. At "suggest" a bot gets no tools: before the turn Naota runs a keyword
search over the bot's brain and pastes the best chunks into the prompt. That keeps answers
grounded, but it fails whenever the customer words things differently from the document
("đổi trả" against "hoàn trả"). "auto" solves that by giving the bot the hub's file tools, which
also means write access and every connected data source, driven by a stranger. The owner picked
the middle: "đọc được brain nhưng không ghi".

This module is therefore the complete tool set of that level, kept small on purpose:

1. Three tools, every one read-only: list the documents, search them, open one. No write tool,
   no MCP source, plugin, skill or lazy `naota_run_tool`. For this mode `mcp_hub.discover_all`
   returns exactly this set, so no engine (API, or Claude Code through the hub) sees more.
2. The documents are those of the pre-turn search, slightly fewer. A file is readable only when
   `chatbot_grounding.ds_tai_lieu` lists it; that already leaves out `inbox/` (customer uploads),
   `memory/`, skills, plugins, Naota's convention files and the data cache. On top of that this
   module drops `agents/` and `workflows/`, which hold the owner's internal instructions. The
   tools can never show anything the keyword search could not have put in a prompt anyway.
3. A path typed by the customer is never handed to the filesystem. `docs_read` looks it up in
   that list and only ever opens the listed file: `../`, absolute paths and symlinks go nowhere.
4. Chat-scoped documents stay with their chat. A file under `rieng-theo-nhom/<chat id>/`, or one
   with a `chat_scope` frontmatter line, appears only during a turn of that chat, in all three
   tools and in the reply judge's table of contents (`chatbot_grounding.scoped_paths` is the
   single filter). The chat id comes from the turn the server bound (`turn_context`), in-process
   for API engines and via the `X-Naota-Turn` key for Claude Code, never from a tool argument.
   Without a bound turn there is no chat id, hence no scoped document, and no other chat's file
   is ever named.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from pathlib import Path
from typing import Any

import chatbot_grounding
import turn_context

MODE = 'read_docs'

# Read by the pre-turn search but kept from a stranger holding an "open any document" tool:
# these folders carry the owner's instructions to agents, not knowledge for customers.
_OWNER_FOLDERS = frozenset(('agents', 'workflows'))

_READ_LIMIT = 20_000  # characters one docs_read call returns
_LIST_LIMIT = 8_000  # characters docs_list returns
_SEARCH_HITS = 6  # chunks docs_search returns
_CHUNK_LIMIT = 1_200  # characters kept of each search chunk
INDEX_MAX = 1_500  # characters of the table of contents given to the reply judge

_FRONTMATTER = re.compile(r'\A---\n.*?\n---\n', re.DOTALL)


def _root(vault_root: Any) -> Path | None:
    """The brain folder as an absolute path, or None when it is missing or not a folder."""
    folder = None
    if vault_root:
        with contextlib.suppress(Exception):
            folder = Path(str(vault_root)).expanduser().resolve()
    return folder if folder is not None and folder.is_dir() else None


def _posix(path: Any) -> str:
    return str(path or '').replace('\\', '/')


def turn_chat_id():
    """The chat of the turn making this tool call, or "" when no turn is bound (and then no
    scoped document is visible).

    An internal API turn carries `doc_scopes` instead, set by the host through
    `chatbot_grounding.add_turn_scopes`. That tuple is returned as is, and the chat id is never
    used as a scope for such a turn, not even when the tuple is empty."""
    bound = turn_context.current() or {}
    if 'doc_scopes' in bound:
        return tuple(bound.get('doc_scopes') or ())
    return str(bound.get('chat_id') or '').strip()


def turn_files() -> tuple:
    """Documents of the bot making this tool call: the files in its Agent's Documents section,
    never the whole brain. With no bot on the turn the answer is empty (fail closed)."""
    bound = turn_context.current() or {}
    bot_id = str(bound.get('bot_id') or '')
    partner = str(bound.get('bot_partner') or '')
    # Imported here: chatbot_runtime imports this module. Any failure means no documents.
    try:
        from chatbot_runtime import bot_doc_files_by_id

        return bot_doc_files_by_id(bot_id, partner)
    except Exception:  # noqa: BLE001 - fail closed
        return ()


def _inside(root: Path, rel: str) -> bool:
    """True when `rel` still resolves inside `root` (a symlink out of the brain does not)."""
    with contextlib.suppress(OSError):
        return (root / rel).resolve().is_relative_to(root)
    return False


def _in_skipped_folder(rel: str) -> bool:
    folders = rel.split('/')[:-1]
    return any(folder.lower() in _OWNER_FOLDERS for folder in folders)


def allowed_docs(vault_root: Any, chat_id: Any = None, files: tuple | None = None) -> list[str]:
    """Every document the tools may show, as relative posix paths in a stable order. `chat_id`
    adds that chat's scoped documents (see `chatbot_grounding.scoped_paths`); `files` narrows the
    list to the bot's Agent documents (`turn_files`; None means the whole brain, for callers
    outside a bot turn)."""
    root = _root(vault_root)
    if root is None:
        return []
    listed = chatbot_grounding.ds_tai_lieu(root, chat_id, files)
    return [rel for rel in listed if not _in_skipped_folder(rel) and _inside(root, rel)]


def _clean_request(requested: Any) -> str:
    text = _posix(requested).strip()
    while text.startswith('./'):
        text = text[2:]
    return text.lstrip('/')


def _file_name(rel: str) -> str:
    return rel.rsplit('/', 1)[-1]


def _match(
    vault_root: Any, requested: Any, chat_id: Any = None, files: tuple | None = None
) -> str | None:
    """The listed document a request points at, or None. Tried in order: the exact path, the
    path ignoring case, then a file name that only one document has (models often leave out the
    folder)."""
    wanted = _clean_request(requested)
    if not wanted:
        return None
    docs = allowed_docs(vault_root, chat_id, files)
    if wanted in docs:
        return wanted
    folded = wanted.lower()
    same_path = next((doc for doc in docs if doc.lower() == folded), None)
    if same_path is not None:
        return same_path
    name = _file_name(folded)
    same_name = [doc for doc in docs if _file_name(doc).lower() == name]
    return same_name[0] if len(same_name) == 1 else None


def _headings(vault_root: Any, chat_id: Any = None, files: tuple | None = None) -> dict:
    """{path: [section titles]} taken from the cached keyword index, with no extra disk scan."""
    root = _root(vault_root)
    if root is None:
        return {}
    readable = set(allowed_docs(root, chat_id, files))
    scoped = chatbot_grounding.scoped_docs(root, chat_id, files) or None
    chunks = chatbot_grounding.chi_muc(root, scoped, files).get('manh') or []
    titles: dict = {}
    for chunk in chunks:
        path = _posix(chunk.get('path'))
        if path in readable:
            found = titles.setdefault(path, [])
            title = str(chunk.get('ten') or '').strip()
            # The document's own name is not a section heading.
            if title and title != Path(path).stem and title not in found:
                found.append(title)
    for path in readable:
        titles.setdefault(path, [])
    return titles


def _fit_lines(lines, budget: int, step: int, overflow) -> list:
    """Keep lines while `used + len(line) <= budget`, each costing len(line) + 1; when one does
    not fit, append `overflow(kept_count)` and stop."""
    kept = []
    used = 0
    for line in lines:
        if used + len(line) + step > budget:
            kept.append(overflow(len(kept)))
            break
        kept.append(line)
        used += len(line) + 1
    return kept


def table_of_contents(
    vault_root: Any, max_chars: int = INDEX_MAX, chat_id: Any = None, files: tuple | None = None
) -> str:
    """One line per document ("path: heading · heading"), cut at `max_chars`; empty when the
    brain has no documents. The reply judge uses it: a bot able to open documents itself should
    not be muted just because the customer's words missed the keyword search."""
    titles = _headings(vault_root, chat_id, files)
    lines = []
    for path in sorted(titles):
        heads = titles[path]
        lines.append(f'{path}: {" · ".join(heads[:8])}' if heads else path)
    return '\n'.join(_fit_lines(lines, max_chars, 1, lambda _kept: '…'))


# ---- the three tools -------------------------------------------------------------------------
def _spec(name: str, description: str, properties: dict, required: list) -> dict:
    schema = {'type': 'object', 'properties': properties, 'required': required}
    return dict(fn=name, server='naota', name=name, description=description, schema=schema)


def _route_entry(handler) -> dict:
    return dict(
        call=handler,
        source_type='builtin',
        source_id='naota-bot-docs',
        effect='read',
        required_mode='readonly',
        health='healthy',
    )


_SEARCH_HELP = (
    'Tìm trong tài liệu của bạn các đoạn chứa chữ của câu hỏi. Khách hay dùng chữ khác tài liệu, '
    'nên tìm không ra thì thử lại bằng từ đồng nghĩa hoặc cách gọi khác trước khi kết luận là '
    'không có.'
)
_LIST_HELP = (
    'Liệt kê mọi tài liệu của bạn kèm tên các mục trong từng tài liệu. Dùng khi tìm theo chữ '
    'không ra, để tự chọn tài liệu có vẻ đúng chủ đề rồi mở ra đọc.'
)
_READ_HELP = (
    'Mở đọc trọn một tài liệu theo đường dẫn lấy từ naota_docs_list hoặc naota_docs_search.'
)


def _no_hit_text(query: str) -> str:
    return (
        f"Không có đoạn nào chứa các chữ của '{query}'. Thử lại bằng từ khác (từ đồng nghĩa, "
        'cách gọi khác, có dấu hoặc không dấu), hoặc xem naota_docs_list để chọn tài liệu.'
    )


def _chunk_text(hit: dict) -> str:
    body = str(hit.get('text') or '')
    if len(body) > _CHUNK_LIMIT:
        body = body[:_CHUNK_LIMIT] + '…'
    source = str(hit.get('path')).replace('\\', '/')
    return f'### {hit.get("ten")}\n(nguồn: {source})\n\n{body}'


def _document_text(root: Path, rel: str) -> str:
    target = (root / rel).resolve()
    if not _inside(root, rel):
        return 'ERROR: tài liệu này nằm ngoài brain nên không đọc được.'
    try:
        text = target.read_text(encoding='utf-8', errors='replace')
    except OSError as err:
        return f"ERROR: không đọc được '{rel}': {type(err).__name__}"
    text = _FRONTMATTER.sub('', text, count=1)
    if len(text) > _READ_LIMIT:
        text = f'{text[:_READ_LIMIT]}\n… [cắt, tài liệu dài {len(text):,} ký tự]'
    return f'# {rel}\n\n{text}'


def build(vault_root: Any) -> tuple[list[dict], dict[str, dict]]:
    """(tools_spec, route) for one bot brain; no brain means no tools."""
    root = _root(vault_root)
    if root is None:
        return [], {}

    # One tool set serves every turn of the brain (`discover_all` builds it per request and the
    # Claude Code config file is shared), so the chat id is read when a tool is CALLED, never
    # when the tools are built. The bodies walk the whole brain (`rglob`), which once froze the
    # server for 6 to 7 s on the owner's VPS while a bot answered, so each body runs in a worker
    # thread. The chat id is read first, on the turn's own context, and passed along
    # (asyncio.to_thread copies the context as well).
    def _list_sync(chat_key):
        titles = _headings(root, chat_key, turn_files())
        if not titles:
            return '(brain này chưa có tài liệu nào)'
        lines = []
        for path in sorted(titles):
            heads = titles[path]
            lines.append(f'- {path} | mục: {" · ".join(heads[:12])}' if heads else f'- {path}')

        def overflow(kept):
            return f'… (còn {len(titles) - kept} tài liệu, dùng naota_docs_search để tìm)'

        shown = _fit_lines(lines, _LIST_LIMIT, 0, overflow)
        return f'{len(titles)} tài liệu:\n' + '\n'.join(shown)

    def _search_sync(query, chat_key):
        agent_files = turn_files()
        readable = set(allowed_docs(root, chat_key, agent_files))
        candidates = chatbot_grounding.tim(
            root, query, k=_SEARCH_HITS * 3, chat_id=chat_key, files=agent_files
        )
        hits = [hit for hit in candidates if _posix(hit.get('path')) in readable][:_SEARCH_HITS]
        if hits:
            return '\n\n'.join(_chunk_text(hit) for hit in hits)
        return _no_hit_text(query)

    def _read_sync(path, chat_key):
        rel = _match(root, path, chat_key, turn_files())
        if rel:
            return _document_text(root, rel)
        return (
            f"ERROR: không có tài liệu '{path}' trong danh sách được đọc. "
            'Gọi naota_docs_list để xem đường dẫn đúng.'
        )

    async def list_tool(arguments):
        chat_key = turn_chat_id()
        return await asyncio.to_thread(_list_sync, chat_key)

    async def search_tool(arguments):
        query = str((arguments or {}).get('query') or '').strip()
        if not query:
            return 'ERROR: thiếu query'
        chat_key = turn_chat_id()
        return await asyncio.to_thread(_search_sync, query, chat_key)

    async def read_tool(arguments):
        requested = (arguments or {}).get('path')
        chat_key = turn_chat_id()
        return await asyncio.to_thread(_read_sync, requested, chat_key)

    path_arg = {'type': 'string', 'description': "Đường dẫn tài liệu, vd 'faq/doi-tra.md'"}
    specs = [
        _spec(
            'naota_docs_search',
            _SEARCH_HELP,
            {'query': {'type': 'string', 'description': 'Các từ cần tìm'}},
            ['query'],
        ),
        _spec('naota_docs_list', _LIST_HELP, {}, []),
        _spec('naota_docs_read', _READ_HELP, {'path': path_arg}, ['path']),
    ]
    routes = {
        'naota_docs_search': _route_entry(search_tool),
        'naota_docs_list': _route_entry(list_tool),
        'naota_docs_read': _route_entry(read_tool),
    }
    return specs, routes
