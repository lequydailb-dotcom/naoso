"""Ollama on the owner's own machine gets tools, the file reader understands PDF
and Word, and an Apple chip counts as a GPU.

    python tests/run.py ollama_local_tool_pdf      (NO network, NO Ollama needed)

Bugs found on a Mac mini:
  1. With Ollama (Local) picked, the model "had no tool access": `_api_stream_mcp`
     only loads tools for the providers on one list, `ollama-local` was missing
     from it, so the `ollama_local_chat_with_mcp` branch never ran.
  2. `naota_read_file` opened PDF/DOCX with `read_text` and handed back raw binary.
  4. On an Apple chip the Local Model page said "Chạy bằng CPU và RAM" while Ollama
     ran fully on the GPU: model suggestions only counted a GPU when it had its own
     VRAM, and the chip was detected with `uname -m` (an Intel Python under
     Rosetta sees x86_64)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import io
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ollama-local-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import localefmt  # noqa: E402

localefmt.dat_ngon_ngu_yeu_cau('vi')

import doc_text  # noqa: E402
import main  # noqa: E402
import ollama_catalog  # noqa: E402
import ollama_local  # noqa: E402

failed_labels = []


def expect(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{str(note)[:300]}]'))
    if not passed:
        failed_labels.append(label)


MAIN_SRC = (SERVER / 'main.py').read_text(encoding='utf-8')


# ---- 1. Ollama (Local) is handed the hub's tools ----
def function_body(source, header):
    """Text of one top-level async function, up to the next `async def`."""
    start = source.index(header)
    next_def = source.find('\nasync def ', start + 10)
    return source[start : next_def if next_def != -1 else len(source)]


stream_mcp_src = function_body(MAIN_SRC, 'async def _api_stream_mcp(')
# A branch may be wrapped in `_boc(...)` (the Coding session flag); it is still a direct
# call to some *_chat_with_mcp.
tool_branches = set(
    re.findall(
        r'prov == "([a-z-]+)":\s*\n\s*return (?:_boc\()?engine\.\w+_chat_with_mcp', stream_mcp_src
    )
)
expect(
    'tìm thấy các nhánh có tool của _api_stream_mcp',
    {'ollama-local', 'openrouter', 'deepseek'} <= tool_branches,
    tool_branches,
)
expect(
    'mọi provider có nhánh tool đều được nạp tool (CANARY chống sót như ollama-local)',
    tool_branches <= set(main._API_TOOL_PROVIDERS),
    tool_branches - set(main._API_TOOL_PROVIDERS),
)

received = {}


async def hub_with_one_tool(mode, **kwargs):
    return [{'name': 'naota_read_file'}], {'naota_read_file': 'builtin'}


async def record_local_turn(key, model, messages, reasoning, tools, route):
    received['tools'] = tools
    yield {'type': 'text', 'content': 'ok'}


async def run_local_turn():
    events = main._api_stream_mcp(
        'ollama-local', '', 'qwen3.5:9b', [{'role': 'user', 'content': 'đọc file a.md'}]
    )
    if asyncio.iscoroutine(events):
        events = await events
    return [event async for event in events]


saved_hooks = (
    main.mcp_hub.discover_all,
    main.mcp_hub.registry_inventory,
    main.engine.ollama_local_chat_with_mcp,
    main._hub_enabled,
)
main.mcp_hub.discover_all = hub_with_one_tool
main.mcp_hub.registry_inventory = lambda *args, **kwargs: ([], {})
main.engine.ollama_local_chat_with_mcp = record_local_turn
main._hub_enabled = lambda: True
try:
    asyncio.run(run_local_turn())
    expect(
        'Ollama (Local) đi nhánh có tool và nhận đủ tool của hub',
        [tool['name'] for tool in received.get('tools') or []] == ['naota_read_file'],
        received,
    )
finally:
    (
        main.mcp_hub.discover_all,
        main.mcp_hub.registry_inventory,
        main.engine.ollama_local_chat_with_mcp,
        main._hub_enabled,
    ) = saved_hooks


# ---- 2. Text out of PDF and Word files ----
work_dir = Path(tempfile.mkdtemp(prefix='naota-doc-text-'))


def single_page_pdf(line):
    """Build the smallest valid PDF holding one line of text, by hand, with only the
    standard library (no PDF writer needed)."""
    content = f'BT /F1 12 Tf 72 720 Td ({line}) Tj ET'.encode()
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>',
        b'<< /Length ' + str(len(content)).encode() + b' >>\nstream\n' + content + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    pdf = io.BytesIO()
    pdf.write(b'%PDF-1.4\n')
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(pdf.tell())
        pdf.write(f'{number} 0 obj\n'.encode() + body + b'\nendobj\n')
    xref_at = pdf.tell()
    pdf.write(f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode())
    for offset in offsets:
        pdf.write(f'{offset:010d} 00000 n \n'.encode())
    pdf.write(
        f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n'.encode()
    )
    return pdf.getvalue()


def extract_from(name, data=None):
    """Write `data` (if given) to work_dir/name and return what doc_text pulls out of it."""
    path = work_dir / name
    if data is not None:
        path.write_bytes(data)
    return doc_text.extract(path)


def write_docx(name, members):
    with zipfile.ZipFile(work_dir / name, 'w') as archive:
        for member, text in members.items():
            archive.writestr(member, text)


REPORT_LINE = 'Doanh thu quy ba tang muoi hai phan tram so voi quy hai nho kenh ban le moi'
text = extract_from('bao-cao.pdf', single_page_pdf(REPORT_LINE))
expect(
    'PDF có chữ: bóc ra đúng câu, có đánh số trang',
    REPORT_LINE in text and '--- Trang 1 ---' in text,
    text[:200],
)
text = extract_from('scan.pdf', single_page_pdf(''))
expect('PDF scan (không có chữ): nói thẳng, không trả rỗng', 'gần như không có chữ' in text, text)
expect(
    'PDF hỏng: câu lỗi, không ném ra ngoài',
    extract_from('hong.pdf', b'%PDF-1.4 rac').startswith('ERROR:'),
)

write_docx(
    'hop-dong.docx',
    {
        'word/document.xml': '<w:document><w:body><w:p><w:r><w:t>Điều 1: Bên A &amp; Bên B</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Thời hạn</w:t><w:tab/><w:t>18 tháng</w:t></w:r></w:p></w:body></w:document>'
    },
)
text = extract_from('hop-dong.docx')
expect(
    'DOCX: bóc chữ, giữ xuống dòng theo đoạn, giải mã &amp;',
    text == 'Điều 1: Bên A & Bên B\nThời hạn\t18 tháng',
    text,
)
write_docx('khong-phai.docx', {'a.txt': 'x'})
expect(
    'DOCX thiếu document.xml: câu lỗi rõ',
    'không phải file Word' in extract_from('khong-phai.docx'),
)
real_xml_cap = doc_text.MAX_DOCX_XML_BYTES
doc_text.MAX_DOCX_XML_BYTES = 10  # make the small contract look like a zip bomb
try:
    expect(
        'DOCX giãn ra quá lớn (zip bomb): chặn, không đọc',
        'quá lớn' in extract_from('hop-dong.docx'),
    )
finally:
    doc_text.MAX_DOCX_XML_BYTES = real_xml_cap

hub_src = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
expect(
    'naota_read_file dùng doc_text cho .pdf/.docx (chạy ngoài event loop)',
    'if extension in doc_text.SUFFIXES:' in hub_src
    and 'extension = path.suffix.lower()' in hub_src
    and 'await asyncio.to_thread(doc_text.extract, path)' in hub_src,
)
expect(
    'requirements ghim pypdf',
    re.search(r'^pypdf==\d', (ROOT / 'requirements.txt').read_text(encoding='utf-8'), re.M),
)

# ---- 4. An Apple chip is a GPU ----
ollama_catalog.thu_vien = lambda force=False: {
    'items': [
        {'name': 'qwen3.5:9b', 'size_gb': 6.6, 'tags': ['tools']},
        {'name': 'deepseek-r1:14b', 'size_gb': 9.0, 'tags': ['thinking']},
    ]
}
apple_machine = {
    'source': 'auto',
    'ram_gb': 32,
    'has_gpu': True,
    'vram_gb': 0,
    'gpu_name': ollama_local.APPLE_GPU,
}
apple_picks = ollama_catalog.goi_y(apple_machine)
apple_notes = [pick.get('note', '') for pick in apple_picks]
expect(
    'chip Apple: gợi ý ghi chạy bằng GPU của chip, không phải CPU và RAM',
    apple_notes
    and all('GPU của chip Apple' in note for note in apple_notes)
    and not any('CPU và RAM' in note for note in apple_notes),
    apple_notes,
)
expect(
    'chip Apple: model suy nghĩ dài không bị dán nhãn chậm vì chạy CPU',
    not any(pick.get('cham_vi_nghi') for pick in apple_picks),
    apple_picks,
)
cpu_only_machine = {'source': 'auto', 'ram_gb': 32, 'has_gpu': False, 'vram_gb': 0, 'gpu_name': ''}
expect(
    'máy không GPU vẫn ghi CPU và RAM như cũ',
    any('CPU và RAM' in pick.get('note', '') for pick in ollama_catalog.goi_y(cpu_only_machine)),
)


def rosetta_shell(cmd):
    """uname says x86_64 (Intel Python under Rosetta) but sysctl knows the chip is arm64."""
    return {'hw.optional.arm64': '1\n'}.get(cmd[-1], 'x86_64\n' if cmd[0] == 'uname' else '')


def intel_mac_shell(cmd):
    return 'x86_64\n' if cmd[0] == 'uname' else ''


real_shell = ollama_local._chay
try:
    ollama_local._chay = rosetta_shell
    expect(
        'Python bản Intel qua Rosetta (uname báo x86_64): vẫn nhận ra chip Apple qua sysctl',
        ollama_local.la_apple_silicon(),
    )
    ollama_local._chay = intel_mac_shell
    expect('Mac Intel thật: không phải chip Apple', not ollama_local.la_apple_silicon())
finally:
    ollama_local._chay = real_shell

expect(
    'khai tay RAM trên Mac chip Apple không làm mất GPU dùng chung',
    'if probed.get("gpu_name") == ollama_local.APPLE_GPU:' in MAIN_SRC
    and 'specs["has_gpu"] = True' in MAIN_SRC
    and 'specs["gpu_name"] = probed["gpu_name"]' in MAIN_SRC,
)

print()
if failed_labels:
    print(f'ĐỎ {len(failed_labels)} mục: ' + ', '.join(failed_labels))
    sys.exit(1)
print('Tất cả xanh.')
