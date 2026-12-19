"""Tool gate for one Work/Help step of a Team: an outside action waits for the owner first.

The owner picks how much a team may do on its own (`teams.work_mode`, on the team settings):

- `gated`, the default and the value every older team has: inside its scope the step is free.
  It may read, write files in the brain and in the team folder, and read connections. An outside
  action is stopped before it runs unless the owner approved that exact call for this step. Outside
  means: a hub tool classed `danger` (send, post, pay, order, delete), a plugin tool that needs
  `full`, a shell command not on the read-only list, or a Claude account connector that is not a read.
- `full`: the owner trusts the team to act without asking. This module stays out of the way and the
  step runs at the private chat's `full` level.

Each tool step opens one gate and closes it when the engine is done. The host puts the gate id into
the turn (`turn_context`, key `team_gate`). The hub then finds the gate from the turn key a CLI engine
sends (`X-Naota-Turn`), or from the ContextVar of an engine running in this process. The Claude
engine also receives the id directly for its PreToolUse hook. A refused call is written down with
its tool, exact arguments and fingerprint, and that record becomes the approval request. So the
owner approves what the host saw, not what the model said it would do.

When in doubt the gate refuses. A gated step reaches the hub at level `gated`, which caps like
`auto` (mcp_catalog). A call with no live gate behind it (turn key missing or forged) is refused the
way `auto` refuses; it never gets `full`.

What each provider can enforce (`provider_support`):
- Claude: the PreToolUse hook plus the hub.
- Codex: its own `workspace-write` sandbox without network, plus the hub through the turn key.
- API engines: every tool call already passes through the hub in this process.
- Grok Build: its shell is denied at `auto`, but the turn key cannot reach the hub because its MCP
  entry is one file shared by the brain. A gated step there stays inside scope, and an approved
  outside action has no way to run.
- Antigravity: nothing stops its own tools before they run at this level, so a gated tool step on
  it is refused with an explanation.
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import threading
from pathlib import Path
from typing import Any, Optional

import own_writes
import team_approval
import turn_context

GATED = 'gated'
FULL = 'full'
# X-Naota-Mode of a gated step: tools are listed as at `full`, capped as at `auto`, and the gate
# decides everything in between.
HUB_MODE = 'gated'
# How many refused calls one step keeps; an approval card shows no more actions than this.
MAX_BLOCKED = 5

# Claude Code tools a gated step uses without asking: reading, searching, planning, sub-agents
# (whose own calls come back through this same hook). Writing files is handled separately below.
NATIVE_FREE = frozenset(
    'Read Glob Grep LS NotebookRead TodoWrite TodoRead WebSearch Task Agent BashOutput '
    'KillShell KillBash ExitPlanMode ToolSearch ListMcpResourcesTool ReadMcpResourceTool'.split()
)
NATIVE_WRITE = frozenset({'Write', 'Edit', 'MultiEdit', 'NotebookEdit'})
# Claude Code runs shell commands through `Bash`, or through `PowerShell` on Windows. Both are
# treated as one action per exact command text: other input fields such as `timeout` differ between
# runs, and once made an approved command look like a new one on the rerun. PowerShell is never
# considered read-only here.
SHELL_TOOLS = frozenset({'Bash', 'PowerShell'})
# Native tools an `ask_approval` directive may name ahead of time; they get the same fingerprint
# the gate computes when the call really happens.
NATIVE_DECLARABLE = NATIVE_WRITE | SHELL_TOOLS | frozenset({'WebFetch'})
LABEL_COMMAND_MAX = 160

# Programs that only read. This list is tighter than run_command's `auto` list on purpose: python,
# node, npm and make execute arbitrary code, which may reach the network, so a gated team treats
# them as outside actions. Left out after review: rg (--pre starts a program), tree (can write an
# output file), date (-s sets the clock), file (-C compiles). cd, echo and nl only move or print.
# sed, sort and uniq are judged per call (sed_readonly, sort_readonly, uniq_readonly).
BASH_READ = frozenset(
    'ls cat head tail wc find grep stat du diff pwd which basename dirname realpath cut jq '
    'cd echo nl'.split()
)
# sort long options that write a file or start a program. GNU takes any unique prefix (`--out=x`),
# so a prefix of one of these is refused as well.
_SORT_WRITING_OPTIONS = ('--output', '--compress-program', '--temporary-directory')
# The short forms, -o FILE and -T DIR, also when bundled as in -uo.
_SORT_WRITING_LETTERS = frozenset('oT')
# Programs that stay harmless whatever file names a glob expands into. find, sed, git, sort and
# uniq could be steered by a file named like an option, so they are not here.
_SAFE_WITH_GLOBS = BASH_READ - {'find'}
_GIT_READ_COMMANDS = frozenset(
    'status diff log show ls-files rev-parse describe blame shortlog'.split()
)
# git options that write a file or run a configured helper program.
_GIT_RISKY_OPTIONS = ('--output', '--ext-diff', '--textconv', '-o')
# Places in a step folder whose content runs or configures code, so writing there never counts as
# in scope: plugins load into the server, the engines' settings folders carry hooks, git config can
# start fsmonitor, and Naota/ holds loops and reminders that run by themselves.
PROTECTED_PARTS = (
    'plugins',
    '.claude',
    '.git',
    '.grok',
    '.codex',
    '.agents',
    '.gemini',
    '.antigravity',
    'Naota',
    '.naota',
)
PROTECTED_FILES = ('.mcp.json', '.mcp_hub.json', 'CLAUDE.md', 'AGENTS.md', 'GEMINI.md')
_PROTECTED_FOLDERS_FOLDED = frozenset(name.casefold() for name in PROTECTED_PARTS)
_PROTECTED_NAMES_FOLDED = frozenset(name.casefold() for name in PROTECTED_FILES)
# Any folder with HEAD, objects/ and refs/ is a repository to git, which then obeys its config
# (fsmonitor, diff drivers). A planted `x/HEAD` plus `x/config` once turned `cd x && git status`
# into running code. git ignores a folder without HEAD, so a file called HEAD is protected anywhere.
_REPOSITORY_MARKER = 'head'
_FIND_ACTIONS = frozenset(
    '-exec -execdir -delete -ok -okdir -fprint -fprint0 -fprintf -fls'.split()
)
# A team step that only looked at three files was once held for approval: its command chained them
# with `;` and `|` (`cd ...; cat -n a; echo ----; sed -n 78,95p b; grep -n "x\\|y" c`) and every
# separator counted as an outside action, even inside quotes. Commands are now cut at these
# separators (outside quotes) and every piece is judged alone. Any other operator still means outside.
_COMMAND_SEPARATORS = frozenset({';', '&&', '||', '|'})
# Line breaks are refused wherever they appear; `$` and backticks only where bash would expand them.
_NEWLINES = set('\n\r')
_OPERATOR_CHARS = '();<>|&'
# Throwing output away keeps a command read-only: `2>/dev/null`, `>/dev/null`, `2>&1`.
_DISCARD = re.compile(r'(?:(?<=\s)|^)(?:[12]?>\s*/dev/null|2>&1)(?=\s|$|;|&|\|)')
# A sed script that only prints: `78,95p`, `5p`, `/x/p`. Everything else (-i, w, e, s///w) may
# write a file or run a command.
_SED_PRINT = re.compile(r'^(?:\d+(?:,\d+)?|/[^/]*/(?:,/[^/]*/)?)p$')
_SED_HARMLESS_FLAGS = ('-n', '--quiet', '--silent', '-E', '-r', '--regexp-extended')
_SED_SCRIPT_FLAGS = ('-e', '--expression')
# A connector tool whose last name part starts with one of these verbs only reads.
_READ_VERBS = tuple(
    'get list search read fetch query find describe lookup view count download export '
    'suggest'.split()
)

BLOCK_NOTE = (
    "ERROR: Hành động này ra ngoài phạm vi nên cần chủ nhóm duyệt trước (nhóm đang ở quyền 'cần duyệt'). "
    'NAOSO đã ghi lại ĐÚNG lời gọi này thành yêu cầu duyệt, chưa có gì được thực hiện. Đừng tìm cách khác để làm '
    'cùng việc. Làm xong phần trong phạm vi rồi kết thúc bước, nêu ngắn gọn vì sao cần hành động này.'
)
NO_GATE_NOTE = (
    'ERROR: Hành động ra ngoài của nhóm cần chủ nhóm duyệt, mà lời gọi này không gắn với bước nào đang mở nên '
    'NAOSO không ghi được yêu cầu. Chưa có gì được thực hiện.'
)


class Gate:
    """State of one open gate: the folders the step may write, and what it was refused or allowed."""

    __slots__ = (
        'gate_id',
        'team_id',
        'task_id',
        'step_id',
        'store',
        'roots',
        'blocked',
        'passed',
        'lock',
        'snap',
    )

    def __init__(self, store, team_id: str, task_id: str, step_id: str):
        self.gate_id = 'tg_' + secrets.token_hex(8)
        self.team_id = team_id
        self.task_id = task_id
        self.step_id = step_id
        self.store = store
        self.roots: list = []
        self.blocked: list = []
        self.passed: list = []
        self.lock = threading.Lock()
        self.snap: Optional[dict] = None

    def note_refusal(self, entry: dict) -> None:
        """Keep a refused call for the approval card, once per fingerprint. Caller holds the lock."""
        if all(seen['fp'] != entry['fp'] for seen in self.blocked):
            self.blocked.append(entry)


_OPEN_GATES: dict = {}
_REGISTRY_LOCK = threading.Lock()


def open_gate(store, team_id: str, task_id: str, step_id: str) -> Gate:
    gate = Gate(store, team_id, task_id or '', step_id or '')
    with _REGISTRY_LOCK:
        _OPEN_GATES[gate.gate_id] = gate
    return gate


def set_roots(gate_id: str, roots: list) -> None:
    """Record the folders a gated step may write itself (team folder, brain). The host that built
    the engine calls this, and the protected files in them are fingerprinted right away."""
    gate = get(gate_id)
    if gate is None:
        return
    resolved = []
    for root in roots or []:
        if not root:
            continue
        try:
            resolved.append(str(Path(root).expanduser().resolve()))
        except Exception:  # noqa: BLE001
            continue
    gate.roots = resolved
    gate.snap = protect_snapshot(resolved)


def close_gate(gate_id: str) -> dict:
    with _REGISTRY_LOCK:
        gate = _OPEN_GATES.pop(gate_id, None)
    if gate is None:
        return {'blocked': [], 'passed': []}
    changed = [] if gate.snap is None else protect_changes(gate.roots, gate.snap)
    with gate.lock:
        # A protected file the step changed is reported like a refused action, so the owner looks
        # at it before the job goes on.
        for path in changed[:MAX_BLOCKED]:
            args = {'path': path}
            gate.note_refusal(
                {
                    'fp': team_approval.fingerprint('protected', 'write', args),
                    'kind': 'protected',
                    'name': 'write',
                    'args': args,
                    'label': f'đã sửa file chạy mã hay cấu hình: {path} (kiểm tra trước khi cho làm tiếp)',
                }
            )
        return {
            'blocked': list(gate.blocked),
            'passed': list(gate.passed),
            'protected_changed': changed,
        }


def get(gate_id: Optional[str]) -> Optional[Gate]:
    if not gate_id:
        return None
    with _REGISTRY_LOCK:
        return _OPEN_GATES.get(gate_id)


def current() -> Optional[Gate]:
    """Gate of the turn this call runs in. None outside a turn, outside a team step, or when the
    engine did not send the turn key."""
    turn = turn_context.current() or {}
    return get(turn.get('team_gate'))


def audit_fields() -> dict:
    """Extra fields for the hub's audit line naming the Team step behind a call, so every outside
    call can be matched with its approval. Empty when no gated step is running."""
    gate = current()
    if gate is None:
        return {}
    return {
        'team_gate': gate.gate_id,
        'team_id': gate.team_id,
        'task_id': gate.task_id,
        'step_id': gate.step_id,
    }


def _short_value(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:600]


def _trim(args: Any) -> Any:
    """A bounded copy of the arguments to show on the approval card."""
    if not isinstance(args, dict):
        return str(args)[:600]
    first_items = list(args.items())[:20]
    return {str(key)[:80]: _short_value(value) for key, value in first_items}


def _approval_for(gate: Gate, kind: str, name: str, args: Any, fingerprint: str):
    """The approval id that lets this call through now, or a falsy value."""
    approval = None
    if gate.store is not None and gate.step_id:
        # Consuming the step's approval means the same effect can never happen twice.
        approval = gate.store.consume_fingerprint(gate.step_id, fingerprint)
    if approval or gate.store is None or not gate.task_id:
        return approval
    if job_wide_read(kind, name, args):
        # A plain read the owner already approved in some step of this job needs no new card.
        approval = gate.store.reuse_job_read(gate.team_id, gate.task_id, fingerprint, gate.step_id)
    return approval


def decide(g: Gate, kind: str, name: str, args: Any, label: str) -> tuple:
    """Let one call through or stop it.

    (True, "") when the owner approved exactly this call for this step (that approval is used up
    now) or approved it as a read for the whole job (`job_wide_read`). Otherwise (False, note), and
    the call is recorded for the approval card."""
    fingerprint = team_approval.fingerprint(kind, name, args)
    approval = _approval_for(g, kind, name, args, fingerprint)
    with g.lock:
        if approval:
            g.passed.append(
                {'fp': fingerprint, 'approval_id': approval, 'kind': kind, 'name': name}
            )
            return True, ''
        if len(g.blocked) < MAX_BLOCKED:
            g.note_refusal(
                {
                    'fp': fingerprint,
                    'kind': kind,
                    'name': str(name)[:120],
                    'args': _trim(args),
                    'label': str(label or name)[:300],
                }
            )
    return False, BLOCK_NOTE


def hub_check(name: str, args: Any, label: str = '') -> tuple:
    """Called by the hub and the plugin host for a call that `gated` refuses and `full` allows."""
    gate = current()
    if gate is None:
        return False, NO_GATE_NOTE
    return decide(gate, 'hub', name, args, label or name)


# Shell commands seen by Claude's PreToolUse hook ------------------------------------------------


def sed_readonly(args: list) -> bool:
    """True for sed that only prints and never edits in place. args: the words after `sed`."""
    scripts = []
    script_next = False
    for word in args:
        if script_next:
            scripts.append(word)
            script_next = False
        elif word in _SED_HARMLESS_FLAGS:
            continue
        elif word in _SED_SCRIPT_FLAGS:
            script_next = True
        elif word.startswith('-'):
            # -i, --in-place, -f (script file), -s and any other option.
            return False
        elif not scripts:
            scripts.append(word)
        # Words after the script are input files.
    if not scripts or script_next:
        return False
    return all(_SED_PRINT.match(script.strip()) for script in scripts)


def sort_readonly(args: list) -> bool:
    """True for sort with no output file, temp folder or compress program. args: words after `sort`."""
    for word in args:
        if word.startswith('--'):
            option = word.split('=', 1)[0]
            if len(option) > 2 and any(full.startswith(option) for full in _SORT_WRITING_OPTIONS):
                return False
        elif word.startswith('-') and _SORT_WRITING_LETTERS & set(word[1:]):
            # -o, -T, -uo, -oFILE. Also -to (field separator 'o'), which is stricter than needed.
            return False
        elif word[:1] == '/' and '/' not in word[1:] and word[1:2].lower() in ('o', 't'):
            # Windows sort.exe /O[UTPUT] and /T[EMPORARY], in case a shell finds that one first.
            return False
    return True


def uniq_readonly(args: list) -> bool:
    """True for uniq with one input file at most: uniq writes to a second file name."""
    file_count = 0
    after_double_dash = False
    for word in args:
        if after_double_dash or word == '-' or not word.startswith('-'):
            # The number after -f, -s or -w is counted too, which only makes this stricter.
            file_count += 1
        elif word == '--':
            after_double_dash = True
    return file_count <= 1


def _scan(cmd: str):
    """Walk the command with bash's quoting rules and return (expands, globs).

    expands: there is a backtick, a `$` outside single quotes, or an unquoted `{` (brace expansion
    can turn one word into options such as `{-o,x}`). The one `$` allowed outside single quotes is
    the one right before a closing double quote (`grep "^$" f`), which bash leaves alone.
    globs: there is an unquoted `*`, `?` or `[`.
    A backslash outside single quotes escapes the next character, so `\\'` opens no quote. shlex
    drops quotes, but bash is what runs the command, so its rules are the ones followed here."""
    quote = ''
    globs = False
    position = 0
    length = len(cmd)
    while position < length:
        char = cmd[position]
        if quote == "'":
            if char == "'":
                quote = ''
        elif char == '\\':
            position += 1
            if position < length and cmd[position] in '$`':
                # bash would print an escaped `$` as is; refusing it keeps this check simple.
                return True, globs
        elif char == '`':
            return True, globs
        elif char == '$':
            closes_quote = quote == '"' and cmd[position + 1 : position + 2] == '"'
            if not closes_quote:
                return True, globs
        elif char == '"':
            quote = '"' if not quote else ''
        elif not quote:
            if char == "'":
                quote = "'"
            elif char == '{':
                return True, globs
            elif char in '*?[':
                globs = True
        position += 1
    return False, globs


def _git_readonly(argv: list) -> bool:
    if len(argv) < 2 or argv[1].lower() not in _GIT_READ_COMMANDS:
        return False
    return not any(word.startswith(_GIT_RISKY_OPTIONS) for word in argv[2:])


def _one_readonly(argv: list) -> bool:
    # Only a bare program name counts. For bash `A=/cat touch x` is an assignment followed by
    # `touch`, and `./cat` or `x/cat` may be a file this very step wrote; taking the basename would
    # have read all of them as `cat`.
    if any(char in argv[0] for char in '/\\='):
        return False
    program = argv[0].lower()
    if program == 'sed':
        return sed_readonly(argv[1:])
    if program == 'sort':
        return sort_readonly(argv[1:])
    if program == 'uniq':
        return uniq_readonly(argv[1:])
    if program == 'git':
        return _git_readonly(argv)
    if program not in BASH_READ:
        return False
    if program == 'find':
        return not any(word in _FIND_ACTIONS for word in argv[1:])
    return True


def _split_commands(cmd: str):
    """The command cut into word lists at ; && || |. None when it cannot be read safely or
    contains another operator (redirection, background, subshell)."""
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    # bash would run what follows a `#` in `cat x# ; touch y`, so shlex must not drop it.
    lexer.commenters = ''
    try:
        words = list(lexer)
    except ValueError:
        return None
    pieces = [[]]
    for word in words:
        if word in _COMMAND_SEPARATORS:
            pieces.append([])
        elif word and all(char in _OPERATOR_CHARS for char in word):
            # >, >>, <, &, ( and ): writing, input tricks, background jobs or subshells.
            return None
        else:
            pieces[-1].append(word)
    return pieces


def bash_readonly(command: str) -> bool:
    text = str(command or '').strip()
    if not text or any(char in _NEWLINES for char in text):
        return False
    expands, globs = _scan(text)
    if expands:
        return False
    pieces = _split_commands(_DISCARD.sub(' ', text))
    if pieces is None:
        return False
    if globs:
        # A file called `-i`, `-delete` or `--output=x` would turn into an option.
        for piece in pieces:
            if not piece or os.path.basename(piece[0]).lower() not in _SAFE_WITH_GLOBS:
                return False
    return all(piece and _one_readonly(piece) for piece in pieces)


def protected_rel(rel: Any) -> bool:
    """True for a path, relative to a step folder, that runs or configures code (plugins/, .claude/,
    .git/, Naota/ and the like)."""
    # Compared case-insensitively and without trailing dots or spaces (2026-11-10): Windows and macOS
    # open `Plugins/`, `naota/loops` or `claude.md` as the protected names, so an exact comparison
    # let those spellings through.
    names = []
    for part in Path(str(rel or '')).parts:
        if part in ('', '.'):
            continue
        folded = part.rstrip('. ').casefold()
        if folded:
            names.append(folded)
    if not names:
        return False
    if names[0] in _PROTECTED_FOLDERS_FOLDED or names[-1] in _PROTECTED_NAMES_FOLDED:
        return True
    return '.git' in names or names[-1] == _REPOSITORY_MARKER


def _inside(path: str, roots: list) -> bool:
    """True when the path lies in one of the step folders and is not protected there."""
    if not path or not roots:
        return False
    try:
        target = Path(path).expanduser().resolve()
    except Exception:  # noqa: BLE001
        return False
    for root in roots:
        try:
            relative = target.relative_to(root)
        except ValueError:
            continue
        return not protected_rel(relative)
    return False


def webfetch_free(url: Any) -> bool:
    """Reading a page stays in scope. An address with a query string, credentials, or a path that
    looks like an action or a token may do something (a bot's sendMessage), so it does not."""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(str(url or ''))
    except Exception:  # noqa: BLE001
        return False
    if parsed.scheme not in ('http', 'https') or parsed.query or '@' in parsed.netloc:
        return False
    path = parsed.path.lower()
    return all(word not in path for word in ('/bot', 'send', 'token', 'webhook', 'hook', 'api/'))


def _native_args(tool: str, inp: dict) -> Any:
    """The part of a native call that identifies the action. A shell tool is its command text alone,
    since description, timeout and background flag change between runs of one command."""
    given = inp or {}
    if tool in SHELL_TOOLS:
        return {'command': str(given.get('command') or '')}
    if tool == 'WebFetch':
        # Each step asks something different about a page, but the page itself stays the same.
        return {'url': str(given.get('url') or '')}
    return {key: value for key, value in given.items() if key != 'description'}


# Words that can make a GET request act when they appear in its address: a bot's sendMessage, a
# delete link, an Apps Script /exec, an ntfy publish, a key in the query. A fetch is approved for
# the whole job only when its fully decoded, lower-cased path and query contain none of them. A
# false hit just keeps the approval tied to its step, so the list leans towards matching.
_ACTION_WORDS = tuple(
    'bot send token webhook hook delete remove post publish order pay charge update create '
    'write upload submit key secret auth password login logout subscribe confirm approve cancel '
    'reset exec run trigger macro invoke rpc graphql mutat notify alert message mail sms push '
    'deploy start stop kill fire action command cmd callback redirect'.split()
)
# The only query keys a job-wide read may have: paging, searching and display. Any other key
# (message=, chat_id=, row=, job=...) is how a GET endpoint gets told to do something.
_NAV_QUERY_KEYS = frozenset(
    'page p q query search s lang hl locale tab sort order_by limit offset per_page version v '
    'view section format'.split()
)


def _fully_unquoted(text: str) -> str:
    """Percent-decode repeatedly (five rounds at most) so double encoding hides nothing."""
    from urllib.parse import unquote

    rounds = 0
    while rounds < 5:
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
        rounds += 1
    return text


def job_wide_read(kind: str, name: str, args: Any) -> bool:
    """True for an outside call that only reads, whose approval then holds for every step of the
    same job (a public page approved in one step used to be stopped again in the next).

    Only a native WebFetch of a plain http(s) address can qualify: WebFetch only sends GET, the
    decoded path and query hold no action word, and the query keys are paging, search or display
    keys. Every other call that reaches the gate (hub tools classed write or danger, plugin tools
    above read-only, shell commands off the read-only list, file writes, connector actions) may
    change something, so its approval stays with its own step and is spent once."""
    if kind != 'native' or name != 'WebFetch' or not isinstance(args, dict):
        return False
    from urllib.parse import parse_qsl, urlparse

    try:
        parsed = urlparse(str(args.get('url') or ''))
    except Exception:  # noqa: BLE001
        return False
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or '@' in parsed.netloc:
        return False
    if parsed.params or parsed.fragment:
        return False
    path = _fully_unquoted(parsed.path).lower()
    query = _fully_unquoted(parsed.query).lower()
    for word in _ACTION_WORDS:
        if word in path or word in query:
            return False
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query))
    except ValueError:
        return False
    return all(key in _NAV_QUERY_KEYS for key, _value in pairs)


def is_native(tool: str) -> bool:
    """True for a tool named in an approval request that the PreToolUse hook sees at call time,
    rather than the hub."""
    name = str(tool or '')
    if name in NATIVE_DECLARABLE:
        return True
    return name.startswith('mcp__') and not name.startswith('mcp__naota__')


def short_text(text: Any, n: int = LABEL_COMMAND_MAX) -> str:
    """Text on one line with whitespace squeezed, cut to `n` characters ending in an ellipsis."""
    line = ' '.join(str(text or '').split())
    if len(line) <= n:
        return line
    return line[: n - 1].rstrip() + '…'


def native_label(tool: str, inp: Any) -> str:
    """Summary line of one native call on the card: the tool plus the shortened command, file or
    address. The exact call is kept apart (`call`) for the card's full list."""
    given = inp if isinstance(inp, dict) else {}
    if tool in SHELL_TOOLS:
        target = given.get('command')
    else:
        target = given.get('file_path') or given.get('notebook_path') or given.get('url') or ''
    target = short_text(target)
    if not target:
        return str(tool or '')
    return f'{tool}: {target}'


def classify_native(tool: str, inp: dict, roots: list) -> str:
    """'free' when the call may run now, 'outside' when it needs the owner's approval."""
    name = str(tool or '')
    given = inp or {}
    if name.startswith('mcp__naota__') or name.startswith('mcp__naota-plugins__'):
        # The hub and the plugin host check the gate on their own.
        return 'free'
    if name in NATIVE_FREE:
        allowed = True
    elif name in NATIVE_WRITE:
        target = given.get('file_path') or given.get('notebook_path') or ''
        allowed = _inside(str(target), roots)
    elif name == 'Bash':
        allowed = bash_readonly(given.get('command'))
    elif name == 'WebFetch':
        allowed = webfetch_free(given.get('url'))
    elif name.startswith('mcp__'):
        allowed = name.rsplit('__', 1)[-1].lower().startswith(_READ_VERBS)
    else:
        allowed = False
    return 'free' if allowed else 'outside'


def native_check(gate_id: Optional[str], tool: str, inp: dict) -> tuple:
    gate = get(gate_id)
    if gate is None:
        return False, NO_GATE_NOTE
    if classify_native(tool, inp, gate.roots) == 'free':
        return True, ''
    return decide(gate, 'native', tool, _native_args(tool, inp), native_label(tool, inp))


# Protected files: fingerprinted before a gated step, compared after it ------------------------
# A second line of defence for engines whose own file tools have no hook (Codex in its workspace
# sandbox). A step that changed a file which runs or configures code is held for the owner just
# like a refused action. Naota/ (rewritten by the server all the time) and .claude/skills (the
# server's copy of the skills) are skipped so the server's own writes are not blamed on the step.

PROTECT_MAX_FILES = 2000
_NOT_FINGERPRINTED = ('Naota', '.naota')
_SKIPPED_SUBFOLDERS = ('node_modules', '__pycache__', 'objects', 'lfs', 'logs')
# The server commits the brain by itself (auto-learn, GitHub sync). Files git rewrites at every
# commit (index, HEAD, refs, logs, COMMIT_EDITMSG...) held steps for changes nobody in the team
# made, so they are ignored. Everything else in a git dir is still watched: config and hooks run
# code, and a planted `commondir` or `gitdir` sends git to read config and hooks elsewhere. The rule
# is to watch everything and skip known churn, never the reverse, so a file git starts reading one
# day is watched already. This holds for every git dir inside .git: the main one, each submodule
# (.git/modules/<x>/) and each linked worktree (.git/worktrees/<x>/).
_GIT_CHURN_FOLDERS = frozenset({'objects', 'lfs', 'logs', 'refs', 'rr-cache'})
_GIT_CHURN_FILES = frozenset(
    'index HEAD ORIG_HEAD FETCH_HEAD MERGE_HEAD MERGE_MSG MERGE_MODE MERGE_RR AUTO_MERGE '
    'CHERRY_PICK_HEAD REVERT_HEAD BISECT_LOG COMMIT_EDITMSG packed-refs description shallow '
    'gc.log gc.pid'.split()
)
_NESTED_GIT_KINDS = ('modules', 'worktrees')
# Subfolders whose presence (with HEAD) marks a folder inside .git as a git dir of its own.
_GIT_DIR_SUBFOLDERS = frozenset({'objects', 'refs'})


def _git_inner(parts: tuple) -> tuple:
    """Parts of a path under `.git/`, made relative to the innermost git dir holding it (a
    submodule's or a linked worktree's)."""
    start = 0
    while len(parts) - start > 2 and parts[start] in _NESTED_GIT_KINDS:
        kind = parts[start]
        start += 2
        if kind == 'worktrees':
            break
    return parts[start:]


def _git_noise_dir(rel_parts: tuple) -> bool:
    """For a folder under `.git/`: True when it is objects/, refs/, logs/... right in a git dir."""
    inner = _git_inner(rel_parts)
    return len(inner) == 1 and inner[0] in _GIT_CHURN_FOLDERS


def _git_watched(rel_parts: tuple) -> bool:
    """For a file under `.git/`: False only for files git rewrites on every commit."""
    inner = _git_inner(rel_parts)
    if len(inner) != 1:
        return True
    name = inner[0]
    return name not in _GIT_CHURN_FILES and not name.endswith('.lock')


def _keep_subfolder(relative: Path, folder: str, in_git: bool) -> bool:
    if in_git:
        return not _git_noise_dir(relative.parts[1:] + (folder,))
    if folder in _SKIPPED_SUBFOLDERS:
        return False
    return not (relative == Path('.claude') and folder == 'skills')


def _protected_files(root: Path) -> list:
    found = []
    root = Path(root)
    if not root.is_dir():
        return found
    for name in PROTECTED_PARTS:
        if name in _NOT_FINGERPRINTED:
            continue
        base = root / name
        if not base.is_dir():
            if base.is_file():
                found.append(base)
            continue
        in_git = name == '.git'
        for folder, subfolders, files in os.walk(base):
            relative = Path(folder).relative_to(root)
            subfolders[:] = [sub for sub in subfolders if _keep_subfolder(relative, sub, in_git)]
            for file_name in files:
                if in_git and not _git_watched(relative.parts[1:] + (file_name,)):
                    continue
                found.append(Path(folder) / file_name)
                if len(found) >= PROTECT_MAX_FILES:
                    return found
    for name in PROTECTED_FILES:
        candidate = root / name
        if candidate.is_file():
            found.append(candidate)
    found.extend(_git_dirs_below(root, PROTECT_MAX_FILES))
    return found


# A step whose writes are not hooked (Codex) could plant a repository anywhere in its folders: a
# folder with HEAD, objects/ and refs/ and a config whose fsmonitor or diff driver runs a command,
# or a nested `.git`. A read-only `git status` in a later step would then run it. So the whole tree
# is searched, .git folders included (a git dir can hide in refs/ or objects/, which are not
# watched for churn), and no folder name is skipped, so node_modules/ or Naota/ hides nothing. A
# symlinked folder is watched as a link: os.walk does not enter it, but git would.
# The search stops after this many entries; a brain or a project without build output stays below.
PLANT_SCAN_MAX = 200000
_GIT_CONTROL = ('head', 'config', 'commondir', 'gitdir')


def _control_files(here: Path, by_folded_name: dict, names) -> list:
    """Files git reads commands from in a possible git dir: the named ones, plus hooks/ and info/."""
    picked = [here / by_folded_name[name] for name in names if name in by_folded_name]
    for sub in ('hooks', 'info'):
        for folder, _subfolders, files in os.walk(here / sub):
            picked.extend(Path(folder) / file_name for file_name in files)
    return picked


def _links_to_watch(here: Path, folders: list, files: list) -> list:
    # A symlinked folder, or a dangling link that could become one later. Links to files (such as
    # node_modules/.bin) are no way into git and change with every install.
    watched = []
    for name in folders + files:
        entry = here / name
        if os.path.islink(entry) and (name in folders or not os.path.exists(entry)):
            watched.append(entry)
    return watched


def _under_churn(below_git: tuple) -> bool:
    return any(_git_noise_dir(below_git[:depth]) for depth in range(1, len(below_git) + 1))




def _size_and_time(path: Path):
    try:
        info = path.stat()
    except OSError:
        try:
            # A symlink whose target is gone still exists for this purpose.
            info = path.lstat()
        except OSError:
            return None
    return info.st_size, info.st_mtime_ns


# A step whose writes are not hooked (Codex) can plant a git repository anywhere in its folders: a folder holding HEAD,
# objects/ and refs/, with a config whose fsmonitor or diff driver runs a command, or a nested `.git`. A later step's
# read-only `git status` there would run it. The whole tree is walked for those, .git folders included (a git dir can
# hide inside refs/ or objects/, whose churn is not watched), and nothing is skipped by name, so node_modules/ or
# Naota/ is no hiding place. A symlinked folder is watched as such: os.walk does not follow it and git does.
# The walk stops after this many entries, which a brain or a project without its build output stays well under.
PLANT_SCAN_MAX = 200000
_GIT_CONTROL = ("head", "config", "commondir", "gitdir")


def _git_dirs_below(root: Path, limit: int) -> list:
    out, seen = [], 0

    def control(here: Path, files_cf: dict, names) -> None:
        out.extend(here / files_cf[n] for n in names if n in files_cf)
        for sub in ("hooks", "info"):
            for sp, _sd, sf in os.walk(here / sub):
                out.extend(Path(sp) / f for f in sf)

    for dp, dns, fns in os.walk(root):
        seen += len(dns) + len(fns)
        here = Path(dp)
        rel = here.relative_to(root).parts
        files_cf = {f.casefold(): f for f in fns}
        dirs_cf = {d.casefold() for d in dns}
        # A symlinked folder, or a dangling link that may become one. Links to files (node_modules/.bin) are not git's
        # way in and change with every install.
        out.extend(here / x for x in dns + fns
                   if os.path.islink(here / x) and (x in dns or not os.path.exists(here / x)))
        git_at = next((i for i, x in enumerate(rel) if x.casefold() == ".git"), None)
        if git_at is None:
            if "head" in files_cf:
                # A folder git could take as a repository: watch the files it reads commands from.
                control(here, files_cf, _GIT_CONTROL)
            if ".git" in files_cf and here != root:
                out.append(here / files_cf[".git"])
        else:
            below = rel[git_at + 1:]
            if "head" in files_cf and ("commondir" in files_cf or {"objects", "refs"} <= dirs_cf):
                # A git dir inside a .git: a submodule's, a worktree's, or one hidden in refs/ or objects/. Its HEAD
                # moves with every commit, so only the files that run commands are watched.
                control(here, files_cf, _GIT_CONTROL[1:])
            in_noise = any(_git_noise_dir(below[:i]) for i in range(1, len(below) + 1))
            if rel[0] != ".git" and not in_noise:
                # A nested .git (the root one is watched by _protected_files): everything but commit churn.
                out.extend(here / f for f in fns if _git_watched(below + (f,)))
        if len(out) >= limit or seen >= PLANT_SCAN_MAX:
            break
    return out[:limit]


def protect_snapshot(roots: list) -> dict:
    snapshot = {}
    for root in roots or []:
        for path in _protected_files(Path(root)):
            stamp = _size_and_time(path)
            if stamp is not None:
                snapshot[str(path)] = stamp
    return snapshot


def protect_changes(roots: list, snap: dict) -> list:
    """Watched files that differ from `snap`. A file the server rewrote itself (an engine's MCP
    config, see own_writes.py) is not reported unless someone else changed it too."""
    now = protect_snapshot(roots)
    changed = []
    for path in set(now) | set(snap):
        before, after = snap.get(path), now.get(path)
        if before != after and not own_writes.settled(path, before, after):
            changed.append(path)
    return sorted(changed)


# Providers ----------------------------------------------------------------------------------

# The ids aux_engine uses, written out here so this module stays light to import.
CLAUDE = 'anthropic-cli'
CODEX = 'openai-oauth'
GROK = 'grok-cli'
ANTIGRAVITY = 'antigravity-cli'

_SUPPORTED = {'ok': True, 'approved_actions': True, 'reason': ''}


def _unsupported(reason: str) -> dict:
    return {'ok': False, 'approved_actions': False, 'reason': reason}


def provider_support(
    provider: str,
    *,
    codex_sandbox: Optional[str] = 'workspace-write',
    grok_deny: bool = True,
    api_providers: tuple = (),
) -> dict:
    """Whether a gated tool step can run on this provider: {"ok", "approved_actions" (an approved
    outside action can run there), "reason"}."""
    name = str(provider or CLAUDE)
    if name == CLAUDE:
        return dict(_SUPPORTED)
    if name == CODEX:
        if codex_sandbox == 'workspace-write':
            return dict(_SUPPORTED)
        # The standard Docker image sets NAOTA_CODEX_SANDBOX=off. The earlier wording left a Docker
        # owner on a ChatGPT plan with no way to keep Codex; it now names the setting to change.
        from localefmt import chu  # imported late to keep this module light

        return _unsupported(
            chu(
                'Codex đang chạy không có sandbox riêng (NAOTA_CODEX_SANDBOX=off, mặc định của ảnh '
                'Docker) nên NAOSO không chặn được lệnh máy của nó trước khi chạy. Muốn giữ Codex '
                'trên Docker: đặt NAOTA_CODEX_SANDBOX=auto và cho container chạy được sandbox, xem '
                'tài liệu Cấu hình env',
                'Codex runs without its own sandbox (NAOTA_CODEX_SANDBOX=off, the Docker image '
                'default), so NAOSO cannot stop its shell commands before they run. To keep Codex on '
                'Docker, set NAOTA_CODEX_SANDBOX=auto and let the container run the sandbox, see the '
                'env configuration guide',
            )
        )
    if name in api_providers:
        return dict(_SUPPORTED)
    if name == GROK:
        # Grok takes its hub level from a config file the whole brain shares, which another Grok
        # turn may switch to full mid-step, and its own Write tool can reach any folder.
        return _unsupported(
            'Grok Build đọc mức quyền từ một file cấu hình dùng chung cho cả bộ não và ghi file không giới '
            'hạn thư mục, nên NAOSO không bảo đảm chặn được trước khi chạy'
        )
    if name == ANTIGRAVITY:
        return _unsupported(
            'Antigravity CLI không có cách chặn công cụ của chính nó trước khi chạy ở mức này'
        )
    return _unsupported(f'{name} chưa được kiểm là chặn được công cụ trước khi chạy')


def _joined(names: list, word: str) -> str:
    if len(names) == 1:
        return names[0]
    return ', '.join(names[:-1]) + f' {word} ' + names[-1]


def unsupported_text(reason: str, *, assistant: str = '', choices: tuple = ()) -> str:
    """Message for a gated step that was refused, with the way out first: the runner keeps only 300
    characters, the job list 200, and the reasons above are long (on Docker the "Try again" part
    used to be cut off). `choices` are labels of connected providers this machine can gate, never
    the refused one (main._team_gate_choices). Full mode is never suggested, since that removes the
    approvals instead of fixing the provider."""
    from localefmt import chu  # imported late to keep this module light

    who_vi = assistant or 'trợ lý làm bước này'
    who_en = assistant or 'the assistant of this step'
    names = [str(choice) for choice in choices if choice][:3]
    if not names:
        return chu(
            'Bước này chưa chạy. Chưa có model nào đã kết nối chạy được quyền này: kết nối Claude Code hoặc một API key ở '
            'trang Models, rồi đổi model của {vi_who} ở trang Cộng sự và bấm Thử lại. '
            "Lý do: nhóm ở quyền 'cần duyệt' mà {reason}.",
            'This step did not run. No connected model can run it with approvals: connect Claude Code or an API key on the '
            'Models page, switch {en_who} on the Partners page, then press Try again. '
            'Why: the team needs approvals and {reason}.',
            vi_who=who_vi,
            en_who=who_en,
            reason=reason,
        )
    return chu(
        'Bước này chưa chạy. Ở trang Cộng sự, đổi model của {vi_who} sang {vi_or} rồi bấm Thử lại. '
        "Lý do: nhóm ở quyền 'cần duyệt' mà {reason}.",
        'This step did not run. On the Partners page, switch {en_who} to {en_or}, then press Try again. '
        'Why: the team needs approvals and {reason}.',
        vi_who=who_vi,
        en_who=who_en,
        vi_or=_joined(names, 'hoặc'),
        en_or=_joined(names, 'or'),
        reason=reason,
    )
