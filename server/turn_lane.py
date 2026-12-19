"""Khoá lượt của hub sống lâu hơn một lượt, cho engine được giữ ấm giữa các lượt (warm_pool.py).

Một tiến trình `claude` hay `codex app-server` giữ ấm chỉ nối vào hub MỘT lần, nên header
`X-Naota-Turn` nó gửi cố định suốt đời tiến trình. Làn (lane) cho nó một khoá cố định, và `attach`
trỏ khoá đó vào lượt đang chạy: khoá được ghi vào bảng khoá của turn_context kèm lượt đó, đồng thời
thêm vào danh sách khoá riêng của lượt, nên `reset` của lượt gỡ nó như mọi khoá lượt tự phát. Giữa
hai lượt khoá trỏ về None, giữ đúng luật của turn_context là khoá chết cùng lượt của nó: lệnh còn
chạy dở từ lượt trước không thể nhân danh ai.

`context()` là một context có lượt hiện tại đi theo làn, dành cho tác vụ nền của Claude SDK (hook và
công cụ plugin trong tiến trình chạy ở đó; SDK chỉ tạo nó một lần lúc nối, nếu không nó sẽ thấy mãi
lượt đầu tiên).

Cố ý để ngoài turn_context.py: file đó bị khoá theo bằng chứng kiểm định gốc
(improvement_claude.PROFILE_SOURCES), nên module này làm việc qua bảng của nó thay vì sửa nó."""

from __future__ import annotations

import contextvars
import secrets
import time

import turn_context

# Độ dài khoá làn, tính theo byte ngẫu nhiên trước khi mã hoá base64 an toàn cho URL.
_KEY_BYTES = 24


def _mirrored(field: str, unbound):
    """Thuộc tính đọc thẳng từ lượt chủ; chưa gắn lượt thì trả `unbound()`. Ghi vào thì bỏ qua."""

    def read(self):
        owner = self.owner
        return unbound() if owner is None else getattr(owner, field)

    def ignore_write(self, _value):
        # Giá trị thật nằm ở lượt chủ, nơi đó mới được đổi.
        return None

    return property(read, ignore_write)


class _MirrorBinding(turn_context._Binding):
    """Binding soi gương lượt nó đang gắn: alive, turn và danh sách khoá đều là của lượt chủ.

    Vì vậy reset() của lượt kết thúc mọi thứ làm trong context của làn (current() đọc ra None,
    các khoá đã phát bị bỏ). Không gọi super().__init__: mọi ô đều là cửa sổ nhìn sang lượt chủ."""

    alive = _mirrored('alive', bool)
    turn = _mirrored('turn', dict)
    keys = _mirrored('keys', list)

    def __init__(self, owner=None):
        self.owner = owner


class Lane:
    def __init__(self):
        self.key = secrets.token_urlsafe(_KEY_BYTES)
        self._mirror = _MirrorBinding()

    def attach(self) -> bool:
        """Trỏ làn vào lượt hiện tại cho tới khi lượt đó reset. Ngoài một lượt còn sống thì False."""
        current = turn_context._CURRENT.get()
        usable = current is not None and current.alive and not isinstance(current, _MirrorBinding)
        if usable:
            expires = time.time() + turn_context._KEY_TTL_S
            with turn_context._LOCK:
                turn_context._KEYS[self.key] = (turn_context._copy(current.turn), expires)
                self._mirror.owner = current
            # Để reset() của lượt xoá khoá này khỏi bảng.
            if self.key not in current.keys:
                current.keys.append(self.key)
        else:
            self.detach()
        return usable

    def detach(self) -> None:
        """Về trạng thái không trỏ ai ngay (cuối truy vấn; reset() của lượt cũng làm vậy nếu quên gọi)."""
        with turn_context._LOCK:
            turn_context._KEYS.pop(self.key, None)
            previous = self._mirror.owner
            self._mirror.owner = None
        if previous is not None and self.key in previous.keys:
            previous.keys.remove(self.key)

    # Đóng làn chỉ là thả nó ra; tiến trình giữ ấm gọi tên này khi dừng.
    close = detach

    def turn(self) -> dict | None:
        """Lượt mà khoá của làn đang trỏ tới, hoặc None giữa hai lượt."""
        return turn_context.resolve_key(self.key)

    def context(self) -> contextvars.Context:
        following = contextvars.copy_context()
        following.run(turn_context._CURRENT.set, self._mirror)
        return following
