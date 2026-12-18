"""Safety gate of the Resonance end-to-end pilot (e2e review P1-2): the pilot only runs when it can
PROVE that the brain uses a subscription login, with no route to a paid API or to an unapproved
cloud provider.

Three layers, none of which calls a model:
1. clean_env: the environment of the sandbox server, shaped like an ordinary user's Naota (drops
   the variables of the Claude Code session that runs the runner, keys and provider selectors).
2. scan_settings: looks through the Claude Code settings sources that the chat engine loads
   (`setting_sources` user, project, local and managed) for `apiKeyHelper`, cloud credential
   refresh commands, or an `env` that picks a key, provider or call route. Only key NAMES are
   reported, never values. A file that cannot be read counts as a risk (fail closed).
3. check_auth_status: reads `claude auth status --json`, run with the engine's own binary, cwd and
   environment; it accepts only loggedIn, authMethod claude.ai, apiProvider firstParty and a
   subscriptionType.
Credential precedence: https://code.claude.com/docs/en/authentication#authentication-precedence"""

from __future__ import annotations

import json
import os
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


KEEP = ('CLAUDE_CONFIG_DIR',)


# The user's Claude config dir variable is deliberately kept: dropping it would send the process
# to the default dir, which is a clean profile and not the user's real Naota setup. The auth check
# reads that same directory from this very environment.
def clean_env(environ: dict) -> dict:
    return {
        key: val
        for key, val in environ.items()
        if key.upper() in KEEP
        or (not key.upper().startswith(DROP_PREFIXES) and not key.upper().endswith(DROP_SUFFIXES))
    }


def settings_paths(config_dir: Path, project_dir: Path) -> list:
    out = [
        Path(config_dir) / 'settings.json',
        Path(config_dir) / 'settings.local.json',
        Path(project_dir) / '.claude' / 'settings.json',
        Path(project_dir) / '.claude' / 'settings.local.json',
    ]
    for base in (
        os.environ.get('ProgramFiles', r'C:\Program Files'),
        os.environ.get('ProgramData', r'C:\ProgramData'),
    ):
        out.append(Path(base) / 'ClaudeCode' / 'managed-settings.json')
    out += [
        Path('/Library/Application Support/ClaudeCode/managed-settings.json'),
        Path('/etc/claude-code/managed-settings.json'),
    ]
    return out


# Reports which risky key NAMES exist, never any value.
def scan_settings(paths) -> dict:
    files, risky_any = [], False
    for file_path in paths:
        file_path = Path(file_path)
        record = {
            'source': file_path.name
            if file_path.parent.name in ('.claude', 'ClaudeCode')
            else f'{file_path.parent.name}/{file_path.name}',
            'exists': file_path.is_file(),
            'risky': [],
        }
        if file_path.is_file():
            try:
                doc = json.loads(file_path.read_text(encoding='utf-8') or '{}')
                if not isinstance(doc, dict):
                    raise ValueError('không phải object')
            except Exception:  # noqa: BLE001
                record['risky'] = ['<không đọc được>']
            else:
                record['risky'] = sorted(key for key in RISKY_TOP if doc.get(key))
                env = doc.get('env') if isinstance(doc.get('env'), dict) else {}
                record['risky'] += sorted(
                    f'env.{key}'
                    for key in env
                    if str(key).upper().startswith(RISKY_ENV_PREFIXES)
                    or str(key).upper().endswith(DROP_SUFFIXES)
                )
        risky_any = risky_any or bool(record['risky'])
        files.append(record)
    return {'files': files, 'risky': risky_any}


# Only a Claude subscription login with the first-party provider is accepted.
def check_auth_status(doc) -> tuple:
    if not isinstance(doc, dict):
        return False, 'không đọc được auth status'
    if doc.get('loggedIn') is not True:
        return False, 'CLI chưa đăng nhập'
    if doc.get('authMethod') != 'claude.ai':
        return False, f"phương thức xác thực không phải gói thuê bao: {doc.get('authMethod')!r}"
    if doc.get('apiProvider') != 'firstParty':
        return False, f"nhà cung cấp không phải Anthropic gốc: {doc.get('apiProvider')!r}"
    if not doc.get('subscriptionType'):
        return False, 'không thấy loại gói thuê bao'
    return True, ''


def auth_metadata(doc) -> dict:
    doc = doc if isinstance(doc, dict) else {}
    return {
        key: doc.get(key) for key in ('loggedIn', 'authMethod', 'apiProvider', 'subscriptionType')
    }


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


# Admin-set settings the gate cannot evaluate (managed-settings.json and its drop-in folder):
# their presence is reported and the run stops, listing short descriptions only.
def managed_sources(config_dir: Path, bases=None, registry=None) -> list:
    hits = []
    if bases is None:
        bases = [
            Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'ClaudeCode',
            Path(os.environ.get('ProgramData', r'C:\ProgramData')) / 'ClaudeCode',
            Path('/Library/Application Support/ClaudeCode'),
            Path('/etc/claude-code'),
        ]
    for base_dir in bases:
        base_dir = Path(base_dir)
        if (base_dir / 'managed-settings.json').is_file():
            hits.append(f'{base_dir.name}/managed-settings.json')
        for doc in MANAGED_DIR_NAMES:
            if (base_dir / doc).is_dir():
                hits += [
                    f'{base_dir.name}/{doc}/{child.name}'
                    for child in sorted((base_dir / doc).glob('*.json'))
                ] or [f'{base_dir.name}/{doc}/']
    cfg = Path(config_dir)
    if cfg.is_dir():
        for child in sorted(cfg.iterdir()):
            if (
                child.is_file()
                and child.name != 'settings.json'
                and child.name != 'settings.local.json'
                and any(h in child.name.lower() for h in MANAGED_FILE_HINTS)
            ):
                hits.append(f'config/{child.name}')
    if registry is None:
        registry = _registry_policy_keys()
    hits += [f'registry:{key}' for key in registry]
    return hits


def _registry_policy_keys() -> list:
    if os.name != 'nt':
        return []
    try:
        import winreg
    except ImportError:
        return []
    out = []
    for hive, name in ((winreg.HKEY_LOCAL_MACHINE, 'HKLM'), (winreg.HKEY_CURRENT_USER, 'HKCU')):
        try:
            winreg.CloseKey(winreg.OpenKey(hive, r'SOFTWARE\Policies\ClaudeCode'))
            out.append(name + r'\SOFTWARE\Policies\ClaudeCode')
        except OSError:
            pass
    return out


# Hooks, plugins, MCP and similar can start their own processes outside what the auth gate can
# prove. The report names the keys found so the scope of the guarantee is clear.
def ancillary_sources(paths) -> list:
    out = []
    for file_path in paths:
        file_path = Path(file_path)
        if not file_path.is_file():
            continue
        try:
            doc = json.loads(file_path.read_text(encoding='utf-8') or '{}')
        except Exception:  # noqa: BLE001
            continue
        if isinstance(doc, dict):
            out += [
                f'{file_path.parent.name}/{file_path.name}:{key}'
                for key in ANCILLARY_KEYS
                if doc.get(key)
            ]
    return out


# Compares the engine the runtime WOULD resolve with the configuration the user approved; keys
# missing from expected are not checked.
def check_engines(resolved: dict, expected: dict) -> tuple:
    for engine_role in ('main', 'aux'):
        want = expected.get(engine_role)
        if not want:
            continue
        got = (resolved or {}).get(engine_role) or {}
        for key in ('provider', 'model'):
            if want.get(key) and got.get(key) != want[key]:
                return False, f'{engine_role}.{key} là {got.get(key)!r}, đã duyệt {want[key]!r}'
    if expected.get('claude_model') and (resolved or {}).get('claude_model') not in (
        None,
        '',
        expected['claude_model'],
    ):
        return (
            False,
            f"claude_model là {resolved.get('claude_model')!r}, đã duyệt {expected['claude_model']!r}",
        )
    return True, ''


def _date_re(ddmm: str):
    import re

    doc, m = ddmm.split('/')
    return re.compile(rf'(?<!\d)0?{int(doc)}\s*/\s*0?{int(m)}(?!\d)')


# Each line must hold both the person and the deadline (day/month, optionally with year).
def content_has_triples(text: str, triples) -> list:
    text_lines = str(text or '').lower().splitlines()
    miss = []
    for person, when in triples:
        rx = _date_re(when)
        if not any(
            person.lower() in line_text and rx.search(line_text) for line_text in text_lines
        ):
            miss.append(f'{person} {when}')
    return miss


# The review wake-up must fall inside the window on BOTH ends relative to the reference time.
def review_wake_ok(
    due_at: float, t_ref: float, min_s: float, max_s: float, tol: float = 300
) -> bool:
    return (t_ref + min_s - tol) <= float(due_at) <= (t_ref + max_s + tol)


# Split the product into units where task, person and deadline are judged together: each table
# row, list item or line. Whole sections under one heading are NOT merged, otherwise several tasks
# of one person would borrow a deadline from a different task.
def _units(text: str) -> list:
    import re

    text_lines = str(text or '').splitlines()
    unit_list, current = [], []
    bullet_re = re.compile(r'^\s*(?:[-*+]|\d+[.)])\s+')

    def flush():
        if current:
            unit_list.append('\n'.join(current))
            current.clear()

    for line_text in text_lines:
        stripped = line_text.strip()
        if not stripped:
            flush()
            continue
        if stripped.startswith('|'):
            flush()
            if not re.fullmatch(r'\|?[\s:|-]+\|?', stripped):
                unit_list.append(stripped)
            continue
        if stripped.startswith('#'):
            flush()
            current.append(line_text)
            flush()
            continue
        if bullet_re.match(line_text) and not line_text.startswith((' ', '\t')):
            flush()
            current.append(line_text)
            continue
        if bullet_re.match(line_text) and current and not bullet_re.match(current[0]):
            flush()
        current.append(line_text)
    flush()

    return unit_list + [line_text.strip() for line_text in text_lines if line_text.strip()]


def _norm(s: str) -> str:
    import unicodedata

    return unicodedata.normalize('NFC', str(s or '')).casefold()


def _has_person(unit: str, person: str) -> bool:
    import re

    return re.search(r'(?<!\w)' + re.escape(_norm(person)) + r'(?!\w)', _norm(unit)) is not None


def _has_task(unit: str, item: dict) -> bool:
    unit_text = _norm(unit)
    return any(all(_norm(key) in unit_text for key in alt) for alt in item['task_keys'])


# Only a REVIEW AID, not proof the content is right. A unit mentioning more than one person
# cannot pin down a task/person/deadline relation, so it stays "unverified" for a human to read.
def content_contract(text: str, items) -> dict:
    import re

    unit_list = _units(text)
    out, verdicts = [], []
    for entry in items:
        own_date = _date_re(entry['when'])
        others = [other for other in items if other is not entry]

        own_items = [
            unit_text
            for unit_text in unit_list
            if _has_person(unit_text, entry['who'])
            and not any(_has_person(unit_text, other['who']) for other in others)
        ]
        any_date = re.compile(r'(?<!\d)\d{1,2}\s*/\s*\d{1,2}(?!\d)')
        filler = {'hạn', 'chót', 'người', 'phụ', 'trách', 'việc', 'ngày', 'deadline', 'là', 'và'}
        if any(
            own_date.search(_norm(unit_text)) and _has_task(unit_text, entry)
            for unit_text in own_items
        ):
            val, why = (
                'met',
                'các cụm việc, người, hạn cùng nằm trong một đơn vị (chỉ báo, chưa phải nghiệm thu)',
            )
        elif not own_items:
            if _has_person(text, entry['who']):
                val, why = (
                    'unverified',
                    'có tên nhưng chỉ trong đơn vị nhắc nhiều người: không trích được quan hệ',
                )
            else:
                val, why = 'not_met', 'không thấy tên người này ở đâu trong sản phẩm'
        else:
            hits = []
            for unit_text in own_items:
                norm_unit = _norm(unit_text)
                rest = re.sub(
                    r'(?<!\w)' + re.escape(_norm(entry['who'])) + r'(?!\w)', ' ', norm_unit
                )
                rest = [
                    w
                    for w in re.sub(r'[\W_\d]+', ' ', any_date.sub(' ', rest)).split()
                    if w not in filler
                ]
                wrong_task = [other['who'] for other in others if _has_task(unit_text, other)]
                if wrong_task:
                    hits.append(
                        (
                            'not_met',
                            'việc của người khác nằm ở đơn vị của người này: '
                            + ', '.join(wrong_task),
                        )
                    )
                elif (
                    _has_task(unit_text, entry)
                    and any_date.search(norm_unit)
                    and not own_date.search(norm_unit)
                ):
                    hits.append(
                        (
                            'not_met',
                            'đúng việc nhưng ghi một ngày khác hạn (hay hạn của người khác)',
                        )
                    )
                elif own_date.search(norm_unit) and not _has_task(unit_text, entry):
                    hits.append(
                        ('unverified', 'có mô tả việc không khớp cụm đặc trưng nào')
                        if rest
                        else ('not_met', 'có người và hạn mà không có việc nào')
                    )
                else:
                    hits.append(
                        (
                            'unverified',
                            'không trích được việc hay hạn từ đơn vị của người này '
                            '(tiêu đề, việc không kèm ngày)',
                        )
                    )
            bad = [frame for frame in hits if frame[0] == 'not_met']
            val, why = bad[0] if bad else hits[0]
        out.append({'who': entry['who'], 'verdict': val, 'why': why})
        verdicts.append(val)
    overall = (
        'met'
        if verdicts and all(child == 'met' for child in verdicts)
        else ('not_met' if 'not_met' in verdicts else 'unverified')
    )
    return {'verdict': overall, 'items': out}


# Copy the product file byte for byte out of the pilot temp dir before cleanup, and verify the
# copy's hash against the source.
def preserve_artifact(src: Path, target: Path) -> dict:
    import hashlib
    import shutil

    src, target = Path(src), Path(target)
    if not src.is_file():
        return {'saved': '', 'sha256': '', 'bytes': 0, 'ok': False}
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, target)
    a = hashlib.sha256(src.read_bytes()).hexdigest()
    base_dir = hashlib.sha256(target.read_bytes()).hexdigest()
    return {
        'saved': target.name,
        'sha256': base_dir,
        'bytes': target.stat().st_size,
        'ok': a == base_dir,
    }


# Chat-turn ledger: reserve BEFORE each send and write to disk at once, so a fresh object (the
# runner rebuilt) still sees turns already reserved.
class TurnLedger:
    def __init__(self, path: Path, limit: int):
        self.path, self.limit = Path(path), int(limit)

    def entries(self) -> list:
        try:
            return list(json.loads(self.path.read_text(encoding='utf-8')))
        except Exception:  # noqa: BLE001
            return []

    def _write(self, row_list: list) -> None:
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(row_list, ensure_ascii=False), encoding='utf-8', newline='\n')
        os.replace(tmp, self.path)

    def reserve(self, label: str) -> bool:
        row_list = self.entries()
        if len(row_list) >= self.limit or any(
            item_row.get('label') == label for item_row in row_list
        ):
            return False
        row_list.append({'label': label, 'status': 'reserved'})
        self._write(row_list)
        return True

    def settle(self, label: str, status: str) -> None:
        row_list = self.entries()
        for item_row in row_list:
            if item_row.get('label') == label:
                item_row['status'] = status
        self._write(row_list)

    def used(self) -> int:
        return len(self.entries())


def snapshot_files(root: Path, skip=('Naota',)) -> dict:
    import hashlib

    root = Path(root)
    out = {}
    for file_path in sorted(root.rglob('*')):
        rel = file_path.relative_to(root).as_posix()
        if not file_path.is_file() or rel.split('/', 1)[0] in skip:
            continue
        out[rel] = hashlib.sha256(file_path.read_bytes()).hexdigest()
    return out


# Shows what a chat turn wrote to the brain even when the pilot stopped early.
def snapshot_diff(before_snap: dict, after_snap: dict) -> dict:
    return {
        'added': sorted(key for key in after_snap if key not in before_snap),
        'changed': sorted(
            key for key in after_snap if key in before_snap and after_snap[key] != before_snap[key]
        ),
        'removed': sorted(key for key in before_snap if key not in after_snap),
    }


SEARCH_TOOLS = ('ToolSearch', 'naota_search_tools')


# Tool-search frames only, kept as recorded; no frame found just means the trace did not log one.
def search_calls(tool_frames) -> list:
    out = []
    for frame in tool_frames or []:
        blob = json.dumps(frame, ensure_ascii=False)
        if any(n in blob for n in SEARCH_TOOLS):
            out.append(frame)
    return out


def goal_tool_calls(tool_frames) -> list:
    return [
        frame
        for frame in tool_frames or []
        if any(n in json.dumps(frame, ensure_ascii=False) for n in ('naota_goal', 'naota_task'))
    ]
