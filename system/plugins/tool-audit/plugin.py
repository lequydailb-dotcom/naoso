"""Bundled demo plugin with a hook: counts how often each tool runs and offers a stats tool.

It shows two plugin features:
  1. register_hook('post_tool_call', cb): a callback fired AFTER every tool call, on every
     engine.
  2. Private state under ctx.data_dir (STATE_DIR/plugin-data/tool-audit), never in the vault.

The hook and the tool share one counts.json through the closure below (data_dir is captured at
register time). The manifest ships it disabled (enabled: false) to show the opt-in flow."""

import contextlib
import json
import threading

STATS_TOOL = 'naota_tool_stats'
TOP_N = 20
EMPTY_MESSAGE = (
    'Chưa ghi nhận lượt gọi tool nào. Bật plugin rồi chat vài lượt có gọi tool, sau đó xem lại.'
)


def _summary(counts: dict) -> str:
    busiest = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:TOP_N]
    payload = {
        'total_calls': sum(counts.values()),
        'distinct_tools': len(counts),
        'top': [{'tool': tool, 'calls': calls} for tool, calls in busiest],
    }
    return json.dumps(payload, ensure_ascii=False)


def register(ctx):
    # data_dir already exists when register runs.
    store = ctx.data_dir / 'counts.json'
    guard = threading.Lock()

    def read_counts() -> dict:
        try:
            parsed = json.loads(store.read_text(encoding='utf-8'))
        except Exception:
            parsed = None  # missing or unreadable file: start from zero
        return parsed if isinstance(parsed, dict) else {}

    def count_call(tool_name='', **_ignored):
        # Skip unnamed calls and the stats tool itself, which would only add noise.
        if tool_name and tool_name != STATS_TOOL:
            with guard:
                _bump(read_counts(), tool_name)

    def _bump(counts: dict, tool_name: str) -> None:
        counts[tool_name] = 1 + int(counts.get(tool_name, 0))
        # A failed write only loses this one count.
        with contextlib.suppress(Exception):
            store.write_text(json.dumps(counts, ensure_ascii=False), encoding='utf-8')

    def show_stats(args, call_ctx):
        counts = read_counts()
        return _summary(counts) if counts else EMPTY_MESSAGE

    ctx.register_hook('post_tool_call', count_call)
    ctx.register_tool(
        name='naota_tool_stats',
        description=(
            'Thống kê số lần mỗi tool đã được gọi (do plugin tool-audit ghi qua hook '
            'post_tool_call). Xem tool/nguồn dữ liệu nào Naota hay dùng nhất.'
        ),
        handler=show_stats,
        min_mode='readonly',
        schema={'type': 'object', 'properties': {}},
    )
