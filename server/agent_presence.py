"""Giữ sổ Auto khớp với những file trợ lý thật sự đang có trong bộ não.

Chỉ một hàm, `sync`, cho mọi chỗ host nhìn vào các trợ lý của một bộ não (danh sách Auto ở trang
Partners, lúc cài hay gỡ một gói). Nó làm ba việc, đều là sổ sách riêng của host:

1. Khoá `active` mà file đã mất thì thành `missing` (như trước: mọi cổng của khoá đó đóng lại).
2. Khoá `active` còn file thì được ghi nguồn gốc: gói Store đã đặt file đó (chưa ai sửa), hoặc để
   trống khi file là của chính người dùng.
3. Khoá `missing` mà file đã trở lại thì được nhận lại không cần hỏi khi chẳng có gì phải quyết
   (`GoalStore.agent_restore`): cùng gói đặt lại đúng file của nó, hoặc Auto đang tắt và không có
   mục tiêu nào mở.

Vì sao (chủ báo 11/11/2026): gỡ rồi cài lại một gói Store làm cả 17 trợ lý của nó nằm ở "Auto: cần
xác nhận", bấm từng thẻ một, lần cài lại nào cũng vậy. Câu hỏi đó có để một file khác mang tên cũ
không thừa hưởng được Auto đang chạy. Gói đặt lại trợ lý của chính nó không phải trường hợp ấy, trợ
lý tắt Auto mà không có gì đang mở cũng không phải."""

from __future__ import annotations

import sys

ORIGIN_PACK = 'pack:'


def pack_map(root: str) -> dict:
    """{slug: id gói} của các trợ lý gói chưa bị sửa trong bộ não này; rỗng khi không đọc được sổ gói."""
    try:
        import pack_vault

        return pack_vault.agent_packs(root)
    except Exception as error:  # noqa: BLE001 - sổ gói hỏng không được làm hỏng danh sách Auto
        print(f'[agent presence] pack ledger: {type(error).__name__}: {error}', file=sys.stderr)
        return {}


def pack_name(pack_id: str) -> str:
    """Tên gói đúng như thẻ Store hiện, theo ngôn ngữ người đọc; trả id khi không đọc được gói.

    Đọc từ manifest chứ không từ `packs.installed()`: gói đang tắt nằm trong đó mà không có tên,
    trong khi trợ lý của nó vẫn ở trong bộ não và có thể vẫn đang chờ."""
    fallback = str(pack_id)
    try:
        import localefmt
        import packs

        folder = packs.PACKS_DIR / fallback
        if packs.PACKS_DIR.resolve() not in folder.resolve().parents:
            return fallback
        candidates = (folder / filename for filename in packs.MANIFEST_TEN)
        manifest = next((path for path in candidates if path.is_file()), None)
        data = packs._doc_file(manifest) if manifest else {}
        raw_name = data.get('name') if isinstance(data, dict) else None
        names = packs._ngon_ngu(raw_name, fallback)
        vietnamese = packs._chon(names, 'vi') or fallback
        return localefmt.chu(vietnamese, names.get('en') or vietnamese)
    except Exception:  # noqa: BLE001
        return fallback


def sync(store, root: str, slugs, packs=None) -> dict:
    """Đưa sổ của bộ não `root` về khớp với `slugs`, các trợ lý đang có file ngay lúc này.

    `packs` là `pack_map(root)` khi nơi gọi đã có sẵn. Trả {"missing": [slug], "restored": [slug]}
    để nơi gọi biết có gì đổi không. Trợ lý được nhận lại mà Auto đang bật thì mục tiêu của nó được
    đánh thức, giống như khi chủ tự bấm "cùng trợ lý"."""
    present = {str(slug) for slug in slugs or ()}
    owners = pack_map(root) if packs is None else packs
    recorded = store.agent_origins(root)
    changes = {'missing': [], 'restored': []}
    for entry in store.agents(root):
        key = entry['agent_key']
        slug = entry['slug']
        status = entry['status']
        origin = ORIGIN_PACK + owners[slug] if slug in owners else ''
        on_disk = slug in present
        if status == 'active' and not on_disk:
            store.agent_mark_missing(root, key)
            changes['missing'].append(slug)
        elif status == 'active':
            if recorded.get(key, '') != origin:
                store.agent_set_origin(root, key, origin)
        elif status == 'missing' and on_disk:
            restored = store.agent_restore(root, key, origin=origin)
            if restored is not None:
                changes['restored'].append(slug)
                if restored['enabled']:
                    store.wake_agent_goals(root, key, 'trợ lý có file trở lại')
    return changes
