"""Regression: the X-Naota-Vault header Naota attaches for Codex must actually reach the hub.

Incident: the dashboard was on brain "My Second Brain", yet a TTS order preview ran
against brain "Minh Thư Trần". No connection was broken (mcp_store is global). The hub
simply never received a brain, so it guessed from the most recently updated session on
the WHOLE machine, which belonged to another brain.

Why the header got lost, read straight from the Codex source:
  - `-c key=value`: the key is split with `path.split('.')` and quotes are KEPT
    (codex-rs/config/src/overrides.rs, apply_toml_override). The old key
    `mcp_servers.naota.http_headers."X-Naota-Vault"` produced a header literally named
    `"X-Naota-Vault"`.
  - rmcp-client builds headers with `HeaderName::from_bytes` and `HeaderValue::from_str`;
    a quoted name or a non-ASCII value is DROPPED with a warning
    (codex-rs/rmcp-client/src/utils.rs, build_default_headers).

This test replays those two steps instead of only checking that the override string is in
argv, because that older check (`test_tool_reliability`) stayed GREEN the whole time the
header never reached the hub.

    python tests/run.py codex_vault_header
"""

import _paths  # noqa: F401
import os
import re
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix='naota-codex-vault-'))
os.environ.setdefault('NAOTA_STATE_DIR', str(_TMP / 'state'))
os.environ.setdefault('NAOTA_SESSIONS_DB', str(_TMP / 'conversations.db'))
os.environ.setdefault('BRAINS_DIR', str(_TMP / 'brains'))
(_TMP / 'state').mkdir(parents=True, exist_ok=True)

import mcp_hub  # noqa: E402

fails = []

# The characters HTTP allows in a header name (RFC 7230 token).
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
QUOTED_LEGACY_OVERRIDE = 'mcp_servers.naota.http_headers."X-Naota-Vault"="/x"'


def check(name, cond, detail='') -> None:
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        fails.append(name)


def parse_like_codex(override):
    """Mirror Codex: split at the first '=', split the key on '.', unquote a TOML string."""
    key, value = override.split('=', 1)
    key_path = key.strip().split('.')
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1].replace('\\"', '"').replace('\\\\', '\\')
    return key_path, value


def header_reaching_hub(override):
    """(name, value) when rmcp-client would send this header, None when it is dropped."""
    key_path, value = parse_like_codex(override)
    if len(key_path) != 4 or key_path[:3] != ['mcp_servers', 'naota', 'http_headers']:
        return None
    name = key_path[3]
    if not _HEADER_NAME.match(name) or not value.isascii():
        return None
    return name, value


def vault_overrides(overrides):
    return [item for item in overrides if 'X-Naota-Vault' in item]


brains_dir = _TMP / 'brains'
accented_brain = brains_dir / 'Minh Thư Trần'
plain_brain = brains_dir / 'My Second Brain'
for brain_dir in (accented_brain, plain_brain):
    brain_dir.mkdir(parents=True, exist_ok=True)

# 1. The old quoted key yields a dead header; the new one survives, for both brain names.
check(
    'CANARY: khoá có dấu nháy bị Codex đọc thành tên header không hợp lệ',
    header_reaching_hub(QUOTED_LEGACY_OVERRIDE) is None,
)
for brain_dir in (plain_brain, accented_brain):
    override = mcp_hub.codex_vault_override(str(brain_dir))
    header = header_reaching_hub(override)
    check(f"header brain '{brain_dir.name}' tới được hub", header is not None, override)
    if not header:
        continue
    header_name, header_value = header
    check(
        f'tên header đúng X-Naota-Vault ({brain_dir.name})',
        header_name == 'X-Naota-Vault',
        header_name,
    )
    root, source, broken = mcp_hub.resolve_vault(header_value)
    check(
        f"hub đọc ra ĐÚNG brain '{brain_dir.name}' từ header",
        root and Path(root).resolve() == brain_dir.resolve() and source == 'header' and not broken,
        (root, source, broken),
    )

# 2. The hub still understands the older ways a path could arrive.
root, source, _ = mcp_hub.resolve_vault(str(accented_brain))
check('đường dẫn có dấu gửi nguyên văn vẫn dùng được', source == 'header')
# Starlette decodes raw header bytes as latin-1, so UTF-8 paths arrive mangled like this.
mangled_path = str(accented_brain).encode('utf-8').decode('latin-1')
root, source, _ = mcp_hub.resolve_vault(mangled_path)
check(
    'byte UTF-8 thô bị giải thành latin-1 vẫn đọc ra đúng brain',
    source == 'header' and Path(root).resolve() == accented_brain.resolve(),
    (root, source),
)

# 3. Switching brains back and forth on ONE CodexCLI leaves only the current brain.
cli_overrides = [
    'model_reasoning_effort=high',
    'mcp_servers.naota.http_headers."X-Naota-Vault"="/cu"',
]
for brain_dir in (plain_brain, accented_brain, plain_brain):
    mcp_hub.dat_codex_vault(cli_overrides, str(brain_dir))
remaining = vault_overrides(cli_overrides)
check('đổi brain A -> B -> A chỉ còn MỘT override brain', len(remaining) == 1, remaining)
check(
    'override còn lại là brain hiện tại (A)',
    remaining
    and mcp_hub.resolve_vault(header_reaching_hub(remaining[0])[1])[0]
    == str(plain_brain.resolve()),
    remaining,
)
check('không đụng các override khác', 'model_reasoning_effort=high' in cli_overrides)
mcp_hub.dat_codex_vault(cli_overrides, None)
check(
    'không có brain thì bỏ override brain, không để lại brain cũ',
    not vault_overrides(cli_overrides),
    cli_overrides,
)

print(('ĐỎ: ' + str(len(fails))) if fails else 'XANH: tất cả đều qua')
sys.exit(1 if fails else 0)
