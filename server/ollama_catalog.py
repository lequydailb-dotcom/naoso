"""Catalogue of Ollama models, used for suggestions and for search.

Why the app ships its own catalogue
-----------------------------------
Ollama has no public JSON API for its model library. `/api/tags` belongs to one running Ollama server
and lists what that machine has installed, which is something else entirely. The whole library can
only be had by scraping the HTML of ollama.com/search, a page with no contract that may change at any
time.

So this module has two layers:

  BUNDLED LIST (`_BUNDLED`, in this file): shipped with the app, always present, no network needed.
  It is refreshed with each Naota release, so it does not go stale forever.

  LIVE SOURCE (`dat_nguon_song`): a pluggable function returning entries shaped like the bundled
  ones. Nothing is plugged in yet. Once a scraper exists and has been tested against the real page it
  registers here, and neither the cache nor the rest of this module needs to change.

Why no scraper yet: shipping a parser for a page it never ran against would hand the risk to users
instead of handing them a feature. The bundled list means the tab is never empty, even on the very
first run before any cache exists, which is the gap a "keep the old cache" approach cannot close.

Sizes below are in GB for the default quantization (usually q4) at release time. They only decide
whether a model fits the machine, so a few hundred MB either way does not change the answer.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import localefmt


def muc(name, size_gb, ho, mo_ta, nhan):
    return {
        'name': name,
        'size_gb': size_gb,
        'family': ho,
        'description': mo_ta,
        'tags': list(nhan),
    }


# Each row: name, default size in GB, family, short description, capability tags.
_BUNDLED = (
    # Plain Qwen3 is a HYBRID model that may think at length before answering, and on a CPU that
    # thinking is where all the time goes. Seen on a 2 vCPU VPS: qwen3:4b got "Say hi in 3 words",
    # produced close to 2,800 thinking tokens and timed out, while the instruct build answered in
    # 23 seconds. Hence the honest `thinking` tag and an instruct build ready to recommend.
    (
        'qwen3:4b-instruct',
        2.5,
        'qwen',
        'Trả lời thẳng, không suy nghĩ dài dòng - hợp nhất cho máy không GPU.',
        ('tools',),
    ),
    (
        'qwen3:4b',
        2.6,
        'qwen',
        'Nhỏ mà chắc tay, biết suy nghĩ trước khi trả lời.',
        ('tools', 'thinking'),
    ),
    (
        'qwen3:8b',
        5.2,
        'qwen',
        'Cân bằng giữa chất lượng và tốc độ, hợp máy 16GB RAM.',
        ('tools', 'thinking'),
    ),
    (
        'qwen3:14b',
        9.3,
        'qwen',
        'Khá hơn hẳn bản 8b khi viết dài và suy luận nhiều bước.',
        ('tools', 'thinking'),
    ),
    ('qwen3:32b', 20.0, 'qwen', 'Mạnh, cần GPU khá hoặc nhiều RAM.', ('tools', 'thinking')),
    ('qwen3-coder:30b', 19.0, 'qwen', 'Chuyên viết và đọc code.', ('tools',)),
    (
        'llama3.1:8b',
        4.9,
        'llama',
        'Bản phổ thông của Meta, tài liệu và ví dụ nhiều nhất.',
        ('tools',),
    ),
    ('llama3.2:3b', 2.0, 'llama', 'Rất nhẹ, hợp máy yếu hoặc chạy nền.', ('tools',)),
    (
        'llama3.3:70b',
        43.0,
        'llama',
        'Chất lượng cao nhất dòng Llama, đòi máy rất mạnh.',
        ('tools',),
    ),
    ('gemma3:4b', 3.3, 'gemma', 'Nhẹ, của Google, đọc được cả ảnh.', ('vision',)),
    ('gemma3:12b', 8.1, 'gemma', 'Bản vừa tầm của Gemma 3, có thị giác.', ('vision',)),
    ('gemma3:27b', 17.0, 'gemma', 'Bản lớn của Gemma 3.', ('vision',)),
    (
        'deepseek-r1:8b',
        5.2,
        'deepseek',
        'Suy luận từng bước, hợp phân tích và giải toán.',
        ('thinking',),
    ),
    (
        'deepseek-r1:14b',
        9.0,
        'deepseek',
        'Bản suy luận vừa tầm, cần khoảng 16GB RAM.',
        ('thinking',),
    ),
    ('deepseek-r1:32b', 20.0, 'deepseek', 'Suy luận mạnh, đòi máy khá.', ('thinking',)),
    ('phi4:14b', 9.1, 'phi', 'Nhỏ gọn nhưng mạnh về logic và toán.', ('tools',)),
    ('mistral:7b', 4.1, 'mistral', 'Nhanh, nhẹ, đa năng.', ('tools',)),
    (
        'mistral-small:24b',
        14.0,
        'mistral',
        'Đa năng, phản hồi nhanh, hợp làm trợ lý thường ngày.',
        ('tools',),
    ),
    (
        'nomic-embed-text',
        0.3,
        'nomic',
        'Sinh vector cho tìm kiếm ngữ nghĩa, không dùng để chat.',
        ('embedding',),
    ),
    ('mxbai-embed-large', 0.7, 'mxbai', 'Vector chất lượng cao cho tìm kiếm.', ('embedding',)),
    ('llava:7b', 4.7, 'llava', 'Đọc và mô tả ảnh.', ('vision',)),
)

# The catalogue does not change by the hour: six hours of cache is plenty.
_CACHE_TTL_S = 6 * 3600
# Callable () -> list registered from elsewhere (see dat_nguon_song); None until then.
_live_source = None


def dat_nguon_song(fn):
    """Register a LIVE catalogue source; `fn()` returns entries shaped like `muc()`.

    No caller yet. It exists so that a scraper, once written and tested, can plug in without
    touching the cache, the suggestions or the endpoint.
    """
    global _live_source
    _live_source = fn


def _cache_file() -> Path:
    import config as cfgmod

    folder = Path(cfgmod.STATE_DIR, 'cache')
    folder.mkdir(parents=True, exist_ok=True)
    return folder / 'ollama_library.json'


def _cached_catalogue():
    try:
        stored = json.loads(_cache_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if isinstance(stored, dict) and isinstance(stored.get('items'), list):
        return stored
    return None


def _from_live_source():
    """A fresh catalogue from the live source (also cached), or None when it is absent or fails."""
    if _live_source is None:
        return None
    try:
        entries = _live_source()
        if not entries:
            return None
        fresh = {'items': entries, 'source': 'live', 'fetched_at': time.time()}
        try:
            _cache_file().write_text(json.dumps(fresh, ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass
        return fresh
    except Exception:
        # A broken live source falls through to the older data; the tab must never be empty.
        return None


def thu_vien(force: bool = False) -> dict:
    """The catalogue in use: {items, source, fetched_at}.

    Preference order: a fresh cache, then the live source when one is registered, then an expired
    cache, then the bundled list. An expired cache beats the bundled list because old fetched data is
    still closer to reality than a list frozen at release time.
    """
    cached = _cached_catalogue()
    if cached and not force:
        age = time.time() - float(cached.get('fetched_at') or 0)
        if age < _CACHE_TTL_S:
            return cached
    live = _from_live_source()
    if live is not None:
        return live
    if cached:
        return cached
    return {'items': [muc(*row) for row in _BUNDLED], 'source': 'builtin', 'fetched_at': 0}


def tim(q: str = '', capability: str = '', sort: str = 'pho-bien') -> list:
    """Filter the catalogue already at hand; fetching is thu_vien()'s job, not this one's."""
    models = list(thu_vien().get('items') or [])
    needle = (q or '').strip().lower()
    if needle:
        models = [
            entry
            for entry in models
            if needle in (entry.get('name') or '').lower()
            or needle in (entry.get('description') or '').lower()
        ]
    if capability:
        models = [entry for entry in models if capability in (entry.get('tags') or [])]
    if sort == 'ten':
        models.sort(key=lambda entry: (entry.get('name') or '').lower())
    elif sort == 'nho-nhat':
        models.sort(key=lambda entry: entry.get('size_gb') or 0)
    return models


# Suggestions that fit the machine

MAX_GOI_Y = 6
# Leave room for the OS and for Naota itself: loading a model as big as all the RAM freezes the
# machine rather than merely slowing it.
CHUA_LAI = 0.8
# Unknown hardware is treated as 8 GB of RAM: a typical VPS, and the level Ollama itself recommends
# for 7-8B models, so a wrong guess errs on the safe side.
RAM_KHI_CHUA_BIET = 8.0

# Sorting flags that live on the entries only while this module ranks them.
_SLOW_FLAG = 'cham_vi_nghi'
_GPU_FLAG = 'chay_gpu'


def _size(entry) -> float:
    return float(entry.get('size_gb') or 0)


def _cpu_note(spills_from_gpu: bool, specs_known: bool) -> str:
    if spills_from_gpu:
        return localefmt.chu(
            'Vượt VRAM, phải bù bằng RAM nên chậm hơn',
            'Exceeds VRAM, spills into RAM so it is slower',
        )
    if not specs_known:
        return localefmt.chu(
            'Chưa đọc được cấu hình máy - đây là mức an toàn',
            'Could not read the machine specs - this is the safe size',
        )
    return localefmt.chu('Chạy bằng CPU và RAM', 'Runs on CPU and RAM')


def _sort_candidates(specs: dict):
    """Split the chat models that fit into (GPU-resident, RAM-bound) lists, each annotated."""
    specs_known = (specs.get('source') or 'unknown') != 'unknown'
    ram = float(specs.get('ram_gb') or 0) or RAM_KHI_CHUA_BIET
    vram = float(specs.get('vram_gb') or 0)
    has_gpu = bool(specs.get('has_gpu'))
    # Apple silicon: the GPU shares system RAM through Metal and there is no separate VRAM. With vram
    # at 0 every model used to land under "Runs on CPU and RAM" although Ollama runs it entirely on
    # the GPU. Anything within the RAM ceiling runs on the chip's GPU.
    apple_chip = has_gpu and vram <= 0 and 'apple' in str(specs.get('gpu_name') or '').lower()
    ceiling = ram * CHUA_LAI
    discrete_gpu = has_gpu and vram > 0
    on_gpu, on_ram = [], []
    for entry in thu_vien().get('items') or []:
        tags = entry.get('tags') or []
        if 'embedding' in tags:
            continue  # vector models are not for chatting
        size = _size(entry)
        if not 0 < size <= ceiling:
            continue
        candidate = dict(entry)
        # A long thinker on a machine WITHOUT a GPU is a trap: the CPU spends ages thinking before
        # the first word appears. It stays in the list but is flagged and ranked after direct
        # answerers.
        slow_thinker = not has_gpu and 'thinking' in tags
        candidate[_SLOW_FLAG] = slow_thinker
        if discrete_gpu and size <= vram:
            candidate['note'] = localefmt.chu(
                'Chạy trọn trong GPU, nhanh nhất', 'Runs fully on the GPU, fastest'
            )
            candidate[_GPU_FLAG] = True
            on_gpu.append(candidate)
            continue
        if apple_chip:
            candidate['note'] = localefmt.chu(
                'Chạy bằng GPU của chip Apple, dùng chung RAM',
                "Runs on the Apple chip's GPU, sharing RAM",
            )
            candidate[_GPU_FLAG] = True
            candidate[_SLOW_FLAG] = False
            on_gpu.append(candidate)
            continue
        candidate['note'] = _cpu_note(discrete_gpu, specs_known)
        if slow_thinker:
            candidate['note'] += localefmt.chu(
                '. Model này suy nghĩ dài trước khi trả lời, trên CPU sẽ rất chậm - nên chọn bản instruct',
                '. This model thinks at length before answering, which is very slow on CPU - pick the instruct version',
            )
        on_ram.append(candidate)
    # Biggest first in both lists: within one tier a larger model nearly always answers better.
    # In the RAM list long thinkers still go last, however big.
    on_gpu.sort(key=lambda entry: -_size(entry))
    on_ram.sort(key=lambda entry: (1 if entry.get(_SLOW_FLAG) else 0, -_size(entry)))
    return on_gpu, on_ram


def goi_y(specs: dict) -> list:
    """Up to six models that fit the machine, SPREAD across tiers rather than piled into one.

    The naive rule ("whatever fits in VRAM goes first") is wrong in kind: a 32 GB RAM machine with an
    8 GB GPU would get the same six models as an 8 GB machine without one, because eight models
    under 8 GB fill every slot. The owner of a strong machine would open the tab and find not a
    single large model, the very thing that machine was bought for.

    So the slots are split:
      - first half: models that fit ENTIRELY in VRAM (fastest), largest first;
      - second half: the largest models RAM can still carry (better quality, slower).
    Without a GPU the first half is empty and the second takes every slot, so the list stays full.

    On the first pass each family (qwen, llama, gemma...) gets one slot only. Otherwise the list
    turns into four qwen3 variants that look like choices but are really one.
    """
    on_gpu, on_ram = _sort_candidates(specs or {})
    chosen: list = []
    families_used: set = set()

    def take(pool, quota):
        """Add up to `quota` entries from `pool`, one per family."""
        added = 0
        for entry in pool:
            if added >= quota or len(chosen) >= MAX_GOI_Y:
                return
            family = entry.get('family') or entry.get('name')
            if family in families_used:
                continue
            families_used.add(family)
            chosen.append(entry)
            added += 1

    take(on_gpu, MAX_GOI_Y // 2)
    take(on_ram, MAX_GOI_Y - len(chosen))
    # Slots still free (too few families, or one list empty): relax the one-per-family rule and fill
    # them anyway; two models of one family beat an empty slot.
    if len(chosen) < MAX_GOI_Y:
        names = {entry['name'] for entry in chosen}
        for entry in on_gpu + on_ram:
            if len(chosen) >= MAX_GOI_Y:
                break
            if entry['name'] in names:
                continue
            chosen.append(entry)
            names.add(entry['name'])
    # Only now order them for display: GPU models first, then largest first within each group. The
    # spread was settled above, so this loses no large model; it just reads top to bottom instead of
    # dropping a 70B model between GPU ones. The flags drive this, not the note, whose wording follows
    # the interface language.
    chosen.sort(
        key=lambda entry: (
            0 if entry.get(_GPU_FLAG) else 1,
            1 if entry.get(_SLOW_FLAG) else 0,
            -_size(entry),
        )
    )
    for entry in chosen:
        # Ranking flags only; the interface never sees them.
        entry.pop(_SLOW_FLAG, None)
        entry.pop(_GPU_FLAG, None)
    return chosen[:MAX_GOI_Y]
