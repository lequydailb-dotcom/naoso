"""Local Ollama gets tools, the file reader extracts PDF and Word text, Apple chips count as GPU.

Run alone:  python tests/run.py ollama_local_tool_pdf
No network and no Ollama needed.

Found on a Mac mini:
  1. With Ollama (Local) selected the model "has no tool access". `_api_stream_mcp` loads tools
     only for a list of providers, `ollama-local` was missing from it, and so the
     `ollama_local_chat_with_mcp` branch never ran.
  2. `naota_read_file` read PDF and DOCX through `read_text` and returned binary noise.
  4. On Apple silicon the Local Model page said "runs on CPU and RAM" while Ollama ran fully on
     the GPU: recommendations only counted a GPU with dedicated VRAM, and the chip was detected
     with `uname -m`, which an Intel Python under Rosetta reports as x86_64.
"""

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

failures = []


def check(label, passed, detail=''):
    tail = '' if passed else f'  [{str(detail)[:300]}]'
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


# Part 1: Ollama (Local) is handed the tools.
main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
function_start = main_py.index('async def _api_stream_mcp(')
has_next = '\nasync def ' in main_py[function_start + 10 :]
function_end = main_py.index('\nasync def ', function_start + 10) if has_next else len(main_py)
function_body = main_py[function_start:function_end]
# A branch may be wrapped in `_boc(...)` (the Coding session flag); it still calls
# *_chat_with_mcp directly.
TOOL_BRANCH = r'prov == "([a-z-]+)":\s*\n\s*return (?:_boc\()?engine\.\w+_chat_with_mcp'
tool_branches = set(re.findall(TOOL_BRANCH, function_body))
check(
    'tìm thấy các nhánh có tool của _api_stream_mcp',
    {'ollama-local', 'openrouter', 'deepseek'} <= tool_branches,
    tool_branches,
)
tool_providers = set(main._API_TOOL_PROVIDERS)
check(
    'mọi provider có nhánh tool đều được nạp tool (CANARY chống sót như ollama-local)',
    tool_branches <= tool_providers,
    tool_branches - tool_providers,
)

captured = {}


async def one_builtin_tool(mode, **_options):
    return [{'name': 'naota_read_file'}], {'naota_read_file': 'builtin'}


async def record_tools(key, model, messages, reasoning, tools, route):
    captured['tools'] = tools
    yield {'type': 'text', 'content': 'ok'}


saved = (
    main.mcp_hub.discover_all,
    main.mcp_hub.registry_inventory,
    main.engine.ollama_local_chat_with_mcp,
    main._hub_enabled,
)
main.mcp_hub.discover_all = one_builtin_tool
main.mcp_hub.registry_inventory = lambda *_args, **_options: ([], {})
main.engine.ollama_local_chat_with_mcp = record_tools
main._hub_enabled = lambda: True
try:

    async def run_turn():
        stream = main._api_stream_mcp(
            'ollama-local', '', 'qwen3.5:9b', [{'role': 'user', 'content': 'đọc file a.md'}]
        )
        if asyncio.iscoroutine(stream):
            stream = await stream
        return [event async for event in stream]

    asyncio.run(run_turn())
    handed = [tool['name'] for tool in captured.get('tools') or []]
    check(
        'Ollama (Local) đi nhánh có tool và nhận đủ tool của hub',
        handed == ['naota_read_file'],
        captured,
    )
finally:
    (
        main.mcp_hub.discover_all,
        main.mcp_hub.registry_inventory,
        main.engine.ollama_local_chat_with_mcp,
        main._hub_enabled,
    ) = saved

# Part 2: extracting text from PDF and Word files.
WORKDIR = Path(tempfile.mkdtemp(prefix='naota-doc-text-'))


def single_page_pdf(text: str) -> bytes:
    """Hand-assemble the smallest PDF holding one line of text, using only the standard library."""
    content = f'BT /F1 12 Tf 72 720 Td ({text}) Tj ET'.encode()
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
    count = len(objects) + 1
    pdf.write(f'xref\n0 {count}\n0000000000 65535 f \n'.encode())
    for offset in offsets:
        pdf.write(f'{offset:010d} 00000 n \n'.encode())
    pdf.write(f'trailer\n<< /Size {count} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n'.encode())
    return pdf.getvalue()


def extract(name, data=None):
    path = WORKDIR / name
    if data is not None:
        path.write_bytes(data)
    return doc_text.extract(path)


sentence = 'Doanh thu quy ba tang muoi hai phan tram so voi quy hai nho kenh ban le moi'
text = extract('bao-cao.pdf', single_page_pdf(sentence))
check(
    'PDF có chữ: bóc ra đúng câu, có đánh số trang',
    sentence in text and '--- Trang 1 ---' in text,
    text[:200],
)
text = extract('scan.pdf', single_page_pdf(''))
check('PDF scan (không có chữ): nói thẳng, không trả rỗng', 'gần như không có chữ' in text, text)
check(
    'PDF hỏng: câu lỗi, không ném ra ngoài',
    extract('hong.pdf', b'%PDF-1.4 rac').startswith('ERROR:'),
)


def write_zip(name, member, content):
    with zipfile.ZipFile(WORKDIR / name, 'w') as archive:
        archive.writestr(member, content)


write_zip(
    'hop-dong.docx',
    'word/document.xml',
    '<w:document><w:body><w:p><w:r><w:t>Điều 1: Bên A &amp; Bên B</w:t></w:r></w:p>'
    '<w:p><w:r><w:t>Thời hạn</w:t><w:tab/><w:t>18 tháng</w:t></w:r></w:p></w:body></w:document>',
)
text = extract('hop-dong.docx')
check(
    'DOCX: bóc chữ, giữ xuống dòng theo đoạn, giải mã &amp;',
    text == 'Điều 1: Bên A & Bên B\nThời hạn\t18 tháng',
    text,
)
write_zip('khong-phai.docx', 'a.txt', 'x')
check('DOCX thiếu document.xml: câu lỗi rõ', 'không phải file Word' in extract('khong-phai.docx'))
saved_limit = doc_text.MAX_DOCX_XML_BYTES
doc_text.MAX_DOCX_XML_BYTES = 10
try:
    check('DOCX giãn ra quá lớn (zip bomb): chặn, không đọc', 'quá lớn' in extract('hop-dong.docx'))
finally:
    doc_text.MAX_DOCX_XML_BYTES = saved_limit

hub_py = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
hub_needles = (
    'extension = path.suffix.lower()',
    'if extension in doc_text.SUFFIXES:',
    'await asyncio.to_thread(doc_text.extract, path)',
)
check(
    'naota_read_file dùng doc_text cho .pdf/.docx (chạy ngoài event loop)',
    all(needle in hub_py for needle in hub_needles),
)
requirements = (ROOT / 'requirements.txt').read_text(encoding='utf-8')
check('requirements ghim pypdf', re.search(r'^pypdf==\d', requirements, re.M))

# Part 4: an Apple chip is a GPU.
ollama_catalog.thu_vien = lambda force=False: {
    'items': [
        {'name': 'qwen3.5:9b', 'size_gb': 6.6, 'tags': ['tools']},
        {'name': 'deepseek-r1:14b', 'size_gb': 9.0, 'tags': ['thinking']},
    ]
}


def machine(has_gpu, gpu_name):
    return {'source': 'auto', 'ram_gb': 32, 'has_gpu': has_gpu, 'vram_gb': 0, 'gpu_name': gpu_name}


apple_picks = ollama_catalog.goi_y(machine(True, ollama_local.APPLE_GPU))
apple_notes = [pick.get('note', '') for pick in apple_picks]
check(
    'chip Apple: gợi ý ghi chạy bằng GPU của chip, không phải CPU và RAM',
    apple_notes
    and all('GPU của chip Apple' in note for note in apple_notes)
    and not any('CPU và RAM' in note for note in apple_notes),
    apple_notes,
)
check(
    'chip Apple: model suy nghĩ dài không bị dán nhãn chậm vì chạy CPU',
    not any(pick.get('cham_vi_nghi') for pick in apple_picks),
    apple_picks,
)
check(
    'máy không GPU vẫn ghi CPU và RAM như cũ',
    any('CPU và RAM' in pick.get('note', '') for pick in ollama_catalog.goi_y(machine(False, ''))),
)


def rosetta_python(command):
    # Under Rosetta uname reports x86_64, while sysctl still knows the chip is arm64.
    if command[-1] == 'hw.optional.arm64':
        return '1\n'
    return 'x86_64\n' if command[0] == 'uname' else ''


def intel_mac(command):
    return 'x86_64\n' if command[0] == 'uname' else ''


saved_runner = ollama_local._chay
try:
    ollama_local._chay = rosetta_python
    check(
        'Python bản Intel qua Rosetta (uname báo x86_64): vẫn nhận ra chip Apple qua sysctl',
        ollama_local.la_apple_silicon(),
    )
    ollama_local._chay = intel_mac
    check('Mac Intel thật: không phải chip Apple', not ollama_local.la_apple_silicon())
finally:
    ollama_local._chay = saved_runner

manual_specs_needles = (
    'if probed.get("gpu_name") == ollama_local.APPLE_GPU:',
    'specs["has_gpu"] = True',
    'specs["gpu_name"] = probed["gpu_name"]',
)
check(
    'khai tay RAM trên Mac chip Apple không làm mất GPU dùng chung',
    all(needle in main_py for needle in manual_specs_needles),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
