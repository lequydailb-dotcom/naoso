"""Safety gate for the Resonance end-to-end pilot (e2e review P1-2).

The pilot may only run once it can PROVE the brain signs in with a subscription and has no way to
reach a paid API or a cloud provider nobody approved. Three layers, none of them calls a model:

1. clean_env builds the sandbox server's environment so it looks like a normal user's Naota: the
   variables of the Claude Code session driving the runner, API keys and provider selectors go.
2. scan_settings reads every Claude Code settings source the chat engine loads (`setting_sources`
   user, project, local and managed) looking for `apiKeyHelper`, cloud credential refresh
   commands, or an `env` block that selects a key, a provider or a call route. Only key NAMES are
   reported, never their values, and a file that cannot be read is treated as risky.
3. check_auth_status inspects `claude auth status --json`, produced with the engine's own binary,
   working folder and environment. Accepted: loggedIn, authMethod claude.ai, apiProvider
   firstParty, and some subscriptionType.

Which credential wins when several exist:
https://code.claude.com/docs/en/authentication#authentication-precedence
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

DROP_PREFIXES = (
    'CLAUDE',
    'ANTHROPIC',
    'OPENAI',
    'OPENROUTER',
    'GEMINI',
    'GOOGLE_',
    'GROQ',
    'XAI',
    'OLLAMA',
    'CODEX',
    'AWS_',
    'AZURE_',
    'VERTEX',
    'BEDROCK',
    'CLOUDSDK',
    'GCLOUD',
)
DROP_SUFFIXES = ('_API_KEY', '_AUTH_TOKEN', '_ACCESS_TOKEN')
RISKY_TOP = (
    'apiKeyHelper',
    'awsAuthRefresh',
    'awsCredentialExport',
    'gcpAuthRefresh',
    'otelHeadersHelper',
)
RISKY_ENV_PREFIXES = (
    'ANTHROPIC_',
    'CLAUDE_CODE_USE_',
    'CLAUDE_CODE_OAUTH',
    'AWS_',
    'GOOGLE_',
    'VERTEX',
    'BEDROCK',
    'AZURE_',
)

# CLAUDE_CONFIG_DIR survives on purpose. Without it the process would fall back to the default
# folder, a blank profile rather than the user's real Naota setup, and the auth check reads its
# folder from this same environment.
KEEP = ('CLAUDE_CONFIG_DIR',)

_AUTH_FIELDS = ('loggedIn', 'authMethod', 'apiProvider', 'subscriptionType')


def _keeps_variable(name: str) -> bool:
    upper = name.upper()
    if upper in KEEP:
        return True
    return not upper.startswith(DROP_PREFIXES) and not upper.endswith(DROP_SUFFIXES)


def clean_env(environ: dict) -> dict:
    return {name: value for name, value in environ.items() if _keeps_variable(name)}


def _managed_folders() -> list:
    """Where an administrator may drop Claude Code policy, per platform."""
    program_files = os.environ.get('ProgramFiles', r'C:\Program Files')
    program_data = os.environ.get('ProgramData', r'C:\ProgramData')
    return [
        Path(program_files) / 'ClaudeCode',
        Path(program_data) / 'ClaudeCode',
        Path('/Library/Application Support/ClaudeCode'),
        Path('/etc/claude-code'),
    ]


def settings_paths(config_dir: Path, project_dir: Path) -> list:
    user = Path(config_dir)
    project = Path(project_dir) / '.claude'
    local_files = [
        user / 'settings.json',
        user / 'settings.local.json',
        project / 'settings.json',
        project / 'settings.local.json',
    ]
    return local_files + [folder / 'managed-settings.json' for folder in _managed_folders()]


def _source_label(path: Path) -> str:
    if path.parent.name in ('.claude', 'ClaudeCode'):
        return path.name
    return f'{path.parent.name}/{path.name}'


def _is_risky_env_name(name) -> bool:
    upper = str(name).upper()
    return upper.startswith(RISKY_ENV_PREFIXES) or upper.endswith(DROP_SUFFIXES)


def _risky_keys(path: Path) -> list:
    """Names of the risky settings in one existing file; unreadable means risky."""
    try:
        doc = json.loads(path.read_text(encoding='utf-8') or '{}')
        if not isinstance(doc, dict):
            raise ValueError('không phải object')
    except Exception:  # noqa: BLE001
        return ['<không đọc được>']
    found = sorted(name for name in RISKY_TOP if doc.get(name))
    env_block = doc.get('env')
    if not isinstance(env_block, dict):
        env_block = {}
    found += sorted(f'env.{name}' for name in env_block if _is_risky_env_name(name))
    return found


def scan_settings(paths) -> dict:
    """List the risky key NAMES of each settings file. Values are never copied out."""
    report = []
    for raw in paths:
        path = Path(raw)
        exists = path.is_file()
        report.append(
            {
                'source': _source_label(path),
                'exists': exists,
                'risky': _risky_keys(path) if exists else [],
            }
        )
    return {'files': report, 'risky': any(entry['risky'] for entry in report)}


def check_auth_status(doc) -> tuple:
    """Pass only a Claude subscription login on Anthropic's own provider."""
    if not isinstance(doc, dict):
        return False, 'không đọc được auth status'
    method = doc.get('authMethod')
    provider = doc.get('apiProvider')
    if doc.get('loggedIn') is not True:
        problem = 'CLI chưa đăng nhập'
    elif method != 'claude.ai':
        problem = f'phương thức xác thực không phải gói thuê bao: {method!r}'
    elif provider != 'firstParty':
        problem = f'nhà cung cấp không phải Anthropic gốc: {provider!r}'
    elif not doc.get('subscriptionType'):
        problem = 'không thấy loại gói thuê bao'
    else:
        return True, ''
    return False, problem


def auth_metadata(doc) -> dict:
    source = doc if isinstance(doc, dict) else {}
    return {field: source.get(field) for field in _AUTH_FIELDS}


MANAGED_DIR_NAMES = ('managed-settings.d',)
MANAGED_FILE_HINTS = ('managed', 'remote-settings', 'policy')
ANCILLARY_KEYS = (
    'hooks',
    'enabledPlugins',
    'extraKnownMarketplaces',
    'mcpServers',
    'enableAllProjectMcpServers',
    'enabledMcpjsonServers',
    'statusLine',
)


def _looks_managed(entry: Path) -> bool:
    if not entry.is_file() or entry.name in ('settings.json', 'settings.local.json'):
        return False
    lowered = entry.name.lower()
    return any(hint in lowered for hint in MANAGED_FILE_HINTS)


def managed_sources(config_dir: Path, bases=None, registry=None) -> list:
    """Administrator settings the gate has no way to judge (managed-settings.json, its drop-in
    folder, policy-looking files, registry policy). Finding any stops the run; only short labels
    are returned."""
    found = []
    for folder in map(Path, _managed_folders() if bases is None else bases):
        if (folder / 'managed-settings.json').is_file():
            found.append(f'{folder.name}/managed-settings.json')
        for drop_in in MANAGED_DIR_NAMES:
            drop_dir = folder / drop_in
            if not drop_dir.is_dir():
                continue
            members = [
                f'{folder.name}/{drop_in}/{child.name}' for child in sorted(drop_dir.glob('*.json'))
            ]
            found.extend(members or [f'{folder.name}/{drop_in}/'])
    config = Path(config_dir)
    if config.is_dir():
        found.extend(
            f'config/{entry.name}' for entry in sorted(config.iterdir()) if _looks_managed(entry)
        )
    policy_keys = _registry_policy_keys() if registry is None else registry
    found.extend(f'registry:{key}' for key in policy_keys)
    return found


def _registry_policy_keys() -> list:
    if os.name != 'nt':
        return []
    try:
        import winreg
    except ImportError:
        return []
    subkey = r'SOFTWARE\Policies\ClaudeCode'
    present = []
    for hive, label in ((winreg.HKEY_LOCAL_MACHINE, 'HKLM'), (winreg.HKEY_CURRENT_USER, 'HKCU')):
        try:
            winreg.CloseKey(winreg.OpenKey(hive, subkey))
        except OSError:
            continue
        present.append(f'{label}\\{subkey}')
    return present


def ancillary_sources(paths) -> list:
    """Settings (hooks, plugins, MCP servers...) that may launch processes of their own, outside
    anything the auth gate can vouch for. Naming them keeps the guarantee honest about its scope."""
    found = []
    for raw in paths:
        path = Path(raw)
        if not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding='utf-8') or '{}')
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(doc, dict):
            continue
        prefix = f'{path.parent.name}/{path.name}'
        found.extend(f'{prefix}:{key}' for key in ANCILLARY_KEYS if doc.get(key))
    return found


def check_engines(resolved: dict, expected: dict) -> tuple:
    """Compare the engines the runtime WOULD pick with what the user approved. A key that the
    approval leaves out is not checked."""
    picked = resolved or {}
    for slot in ('main', 'aux'):
        approved = expected.get(slot)
        if not approved:
            continue
        actual = picked.get(slot) or {}
        for field in ('provider', 'model'):
            if approved.get(field) and actual.get(field) != approved[field]:
                return (
                    False,
                    f'{slot}.{field} là {actual.get(field)!r}, đã duyệt {approved[field]!r}',
                )
    approved_model = expected.get('claude_model')
    if approved_model and picked.get('claude_model') not in (None, '', approved_model):
        return (
            False,
            f'claude_model là {resolved.get("claude_model")!r}, đã duyệt {approved_model!r}',
        )
    return True, ''


def _date_re(ddmm: str):
    day, month = ddmm.split('/')
    return re.compile(rf'(?<!\d)0?{int(day)}\s*/\s*0?{int(month)}(?!\d)')


def content_has_triples(text: str, triples) -> list:
    """Pairs (person, dd/mm) that no single line carries together; a year after the date is fine."""
    lines = str(text or '').lower().splitlines()
    missing = []
    for person, when in triples:
        due = _date_re(when)
        name = person.lower()
        if not any(name in line and due.search(line) for line in lines):
            missing.append(f'{person} {when}')
    return missing


def review_wake_ok(
    due_at: float, t_ref: float, min_s: float, max_s: float, tol: float = 300
) -> bool:
    """The review wake-up must sit inside the allowed window, checked at BOTH ends."""
    earliest = t_ref + min_s - tol
    latest = t_ref + max_s + tol
    return earliest <= float(due_at) <= latest


_BULLET = re.compile(r'^\s*(?:[-*+]|\d+[.)])\s+')
_TABLE_RULE = re.compile(r'\|?[\s:|-]+\|?')
_ANY_DATE = re.compile(r'(?<!\d)\d{1,2}\s*/\s*\d{1,2}(?!\d)')
_FILLER_WORDS = {'hạn', 'chót', 'người', 'phụ', 'trách', 'việc', 'ngày', 'deadline', 'là', 'và'}


def _units(text: str) -> list:
    """Cut the product into the pieces where task, person and deadline are read together: one
    table row, one list item or one line. A whole section under a heading is never one piece,
    or a person with several tasks could take a deadline from the wrong one."""
    lines = str(text or '').splitlines()
    units = []
    block = []

    def close_block():
        if block:
            units.append('\n'.join(block))
            block.clear()

    for line in lines:
        body = line.strip()
        if not body:
            close_block()
        elif body.startswith('|'):
            close_block()
            if not _TABLE_RULE.fullmatch(body):
                units.append(body)
        elif body.startswith('#'):
            close_block()
            units.append(line)
        else:
            bullet = _BULLET.match(line) is not None
            if bullet and not line.startswith((' ', '\t')):
                close_block()
            elif bullet and block and not _BULLET.match(block[0]):
                close_block()
            block.append(line)
    close_block()
    return units + [line.strip() for line in lines if line.strip()]


def _norm(s: str) -> str:
    return unicodedata.normalize('NFC', str(s or '')).casefold()


def _name_pattern(person: str) -> str:
    return r'(?<!\w)' + re.escape(_norm(person)) + r'(?!\w)'


def _has_person(unit: str, person: str) -> bool:
    return re.search(_name_pattern(person), _norm(unit)) is not None


def _has_task(unit: str, item: dict) -> bool:
    folded = _norm(unit)
    return any(all(_norm(key) in folded for key in option) for option in item['task_keys'])


def _leftover_words(unit: str, person: str) -> list:
    """Words of a unit once the person's name, dates, digits and filler words are gone."""
    without_name = re.sub(_name_pattern(person), ' ', _norm(unit))
    plain = re.sub(r'[\W_\d]+', ' ', _ANY_DATE.sub(' ', without_name))
    return [word for word in plain.split() if word not in _FILLER_WORDS]


def _judge_unit(unit: str, entry: dict, others: list, own_date) -> tuple:
    folded = _norm(unit)
    stolen = [other['who'] for other in others if _has_task(unit, other)]
    if stolen:
        return 'not_met', 'việc của người khác nằm ở đơn vị của người này: ' + ', '.join(stolen)
    own_task = _has_task(unit, entry)
    own_due = own_date.search(folded)
    if own_task and _ANY_DATE.search(folded) and not own_due:
        return 'not_met', 'đúng việc nhưng ghi một ngày khác hạn (hay hạn của người khác)'
    if own_due and not own_task:
        if _leftover_words(unit, entry['who']):
            return 'unverified', 'có mô tả việc không khớp cụm đặc trưng nào'
        return 'not_met', 'có người và hạn mà không có việc nào'
    return (
        'unverified',
        'không trích được việc hay hạn từ đơn vị của người này (tiêu đề, việc không kèm ngày)',
    )


def _judge_person(text: str, units: list, entry: dict, items) -> tuple:
    own_date = _date_re(entry['when'])
    others = [other for other in items if other is not entry]
    # Units that name this person and nobody else.
    own_units = [
        unit
        for unit in units
        if _has_person(unit, entry['who'])
        and not any(_has_person(unit, other['who']) for other in others)
    ]
    if any(own_date.search(_norm(unit)) and _has_task(unit, entry) for unit in own_units):
        return (
            'met',
            'các cụm việc, người, hạn cùng nằm trong một đơn vị (chỉ báo, chưa phải nghiệm thu)',
        )
    if not own_units:
        if _has_person(text, entry['who']):
            return (
                'unverified',
                'có tên nhưng chỉ trong đơn vị nhắc nhiều người: không trích được quan hệ',
            )
        return 'not_met', 'không thấy tên người này ở đâu trong sản phẩm'
    findings = [_judge_unit(unit, entry, others, own_date) for unit in own_units]
    failures = [finding for finding in findings if finding[0] == 'not_met']
    return failures[0] if failures else findings[0]


# Only a REVIEW AID, not proof the content is right: it flags likely gaps for a human. When one
# unit names more than one person the task, person and deadline cannot be tied together, so that
# person is left "unverified" for someone to read.
def content_contract(text: str, items) -> dict:
    units = _units(text)
    results = []
    for entry in items:
        verdict, why = _judge_person(text, units, entry, items)
        results.append({'who': entry['who'], 'verdict': verdict, 'why': why})
    verdicts = [result['verdict'] for result in results]
    if verdicts and all(verdict == 'met' for verdict in verdicts):
        overall = 'met'
    elif 'not_met' in verdicts:
        overall = 'not_met'
    else:
        overall = 'unverified'
    return {'verdict': overall, 'items': results}


def _sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def preserve_artifact(src: Path, target: Path) -> dict:
    """Byte-for-byte copy of the product out of the pilot temp folder before it is cleaned up,
    with the copy's hash checked against the original."""
    import shutil

    source = Path(src)
    copy = Path(target)
    if not source.is_file():
        return {'saved': '', 'sha256': '', 'bytes': 0, 'ok': False}
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, copy)
    original_hash = _sha256_of(source)
    copy_hash = _sha256_of(copy)
    return {
        'saved': copy.name,
        'sha256': copy_hash,
        'bytes': copy.stat().st_size,
        'ok': original_hash == copy_hash,
    }


class TurnLedger:
    """Chat-turn budget kept on disk. A turn is booked BEFORE sending and written immediately, so
    a rebuilt runner (a new object) still sees what was already booked."""

    def __init__(self, path: Path, limit: int):
        self.path = Path(path)
        self.limit = int(limit)

    def entries(self) -> list:
        try:
            return list(json.loads(self.path.read_text(encoding='utf-8')))
        except Exception:  # noqa: BLE001
            return []

    def _write(self, row_list: list) -> None:
        staging = self.path.with_suffix('.tmp')
        staging.write_text(json.dumps(row_list, ensure_ascii=False), encoding='utf-8', newline='\n')
        os.replace(staging, self.path)

    def reserve(self, label: str) -> bool:
        booked = self.entries()
        full = len(booked) >= self.limit
        if full or any(turn.get('label') == label for turn in booked):
            return False
        booked.append({'label': label, 'status': 'reserved'})
        self._write(booked)
        return True

    def settle(self, label: str, status: str) -> None:
        booked = self.entries()
        for turn in booked:
            if turn.get('label') == label:
                turn['status'] = status
        self._write(booked)

    def used(self) -> int:
        return len(self.entries())


def snapshot_files(root: Path, skip=('Naota',)) -> dict:
    base = Path(root)
    hashes = {}
    for path in sorted(base.rglob('*')):
        relative = path.relative_to(base).as_posix()
        top = relative.split('/', 1)[0]
        if path.is_file() and top not in skip:
            hashes[relative] = _sha256_of(path)
    return hashes


def snapshot_diff(before_snap: dict, after_snap: dict) -> dict:
    """What a chat turn did to the brain, available even if the pilot stopped early."""
    common = [key for key in after_snap if key in before_snap]
    return {
        'added': sorted(key for key in after_snap if key not in before_snap),
        'changed': sorted(key for key in common if after_snap[key] != before_snap[key]),
        'removed': sorted(key for key in before_snap if key not in after_snap),
    }


SEARCH_TOOLS = ('ToolSearch', 'naota_search_tools')


def _frames_naming(tool_frames, names) -> list:
    return [
        frame
        for frame in tool_frames or []
        if any(name in json.dumps(frame, ensure_ascii=False) for name in names)
    ]


def search_calls(tool_frames) -> list:
    """Tool-search frames exactly as recorded. An empty answer may just mean the trace had none."""
    return _frames_naming(tool_frames, SEARCH_TOOLS)


def goal_tool_calls(tool_frames) -> list:
    return _frames_naming(tool_frames, ('naota_goal', 'naota_task'))
