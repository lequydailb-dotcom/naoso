"""Hình đại diện của trợ lý, dùng chung bộ chỉnh với trang Linh vật (dashboard/pet.js).

Một avatar luôn có `shape` và `palette`. Các khoá còn lại chỉ có khi người dùng đã chọn:
- `color`: mã màu thân, đi kèm palette "custom";
- `eye`: kiểu mắt (den, trang, custom), `eyeColor` khi mắt là custom;
- `eyeSize`: hệ số cỡ mắt, bỏ đi khi bằng 1;
- `image`: ảnh tự tải lên (avatar_upload).
Trợ lý cũ vì thế vẫn giữ đúng dạng {shape, palette}, mắt tự suy theo màu thân.
"""

import re
import secrets

import avatar_upload

SHAPES = ('circle', 'square', 'triangle', 'cloud', 'pentagon', 'star')
# Bộ màu gốc, cũng là bộ để bốc màu mặc định theo slug (`seed % 12`). Thêm màu thì nối vào
# PALETTES bên dưới, không chèn vào đây: đổi thứ tự là mọi trợ lý chưa lưu avatar đổi màu.
PALETTES_MAC_DINH = (
    'amber',
    'pearl',
    'clay',
    'rose',
    'honey',
    'sage',
    'jade',
    'blue',
    'lavender',
    'pink',
    'slate',
    'cocoa',
)
# Màu mở rộng của trang Linh vật. Thiếu ở đây thì máy chủ từ chối (400) màu người dùng vừa chọn.
_EXTRA_PALETTES = ('cam', 'nang', 'chanh', 'bacha', 'thanhthien', 'cham', 'tim', 'ruby', 'custom')
PALETTES = PALETTES_MAC_DINH + _EXTRA_PALETTES
EYES = ('den', 'trang', 'custom')
EYE_SIZE_MIN, EYE_SIZE_MAX = 0.8, 1.5
_COLOR_CODE = re.compile(r'#[0-9a-fA-F]{6}')
_CUSTOM = 'custom'
# Giá trị `image` mà form gửi khi người dùng gỡ ảnh. FastAPI bỏ qua ô form rỗng, nên form
# gửi chữ "none"; chuỗi rỗng vẫn được nhận cho người gọi khác.
_REMOVE_IMAGE = ('', 'none')


def _hex(v):
    """Mã màu #rrggbb viết thường, hoặc None nếu không hợp lệ."""
    if not isinstance(v, str) or not _COLOR_CODE.fullmatch(v):
        return None
    return v.lower()


def _eye_size(v):
    """Hệ số cỡ mắt làm tròn 2 chữ số, hoặc None nếu không phải số hay nằm ngoài khoảng."""
    try:
        size = float(v)
    except (TypeError, ValueError):
        return None
    if size != size:  # NaN không bằng chính nó
        return None
    if size < EYE_SIZE_MIN or size > EYE_SIZE_MAX:
        return None
    return round(size, 2)


def _default_palette(seed):
    return PALETTES_MAC_DINH[seed % len(PALETTES_MAC_DINH)]


def for_agent(meta, slug):
    """Avatar để vẽ trợ lý: giá trị đã lưu nếu hợp lệ, phần thiếu suy từ slug."""
    # Suy từ slug để trợ lý chưa lưu avatar trông giống nhau ở mọi lần tải trang.
    seed = sum(map(ord, slug))
    saved = meta.get('avatar') or {}
    if not isinstance(saved, dict):
        saved = {}
    shape = saved.get('shape')
    palette = saved.get('palette')
    result = {
        'shape': shape if shape in SHAPES else SHAPES[seed % len(SHAPES)],
        'palette': palette if palette in PALETTES else _default_palette(seed),
    }
    body_color = _hex(saved.get('color'))
    if result['palette'] == _CUSTOM:
        if body_color:
            result['color'] = body_color
        else:
            # Ô tự chọn mà không còn mã màu thì không có gì để tô.
            result['palette'] = _default_palette(seed)
    eye = saved.get('eye')
    if eye in EYES:
        eye_color = _hex(saved.get('eyeColor'))
        if eye != _CUSTOM:
            result['eye'] = eye
        elif eye_color:
            result['eye'] = eye
            result['eyeColor'] = eye_color
    size = _eye_size(saved.get('eyeSize'))
    if size is not None and size != 1:
        result['eyeSize'] = size
    # Ảnh tải lên được ưu tiên khi vẽ; hình Naota bên trên vẫn giữ để gỡ ảnh là về như cũ.
    if avatar_upload.hop_le(saved.get('image')):
        result['image'] = saved['image']
    return result


def _checked(value, allowed, code):
    if value not in allowed:
        raise ValueError(code)
    return value


def _checked_color(value, code):
    color = _hex(value)
    if not color:
        raise ValueError(code)
    return color


def for_save(
    previous,
    slug,
    shape=None,
    palette=None,
    color=None,
    eye=None,
    eye_color=None,
    eye_size=None,
    image=None,
):
    """Avatar để ghi vào frontmatter sau khi áp các lựa chọn mới.

    Tham số None là giữ như cũ. Giá trị sai ném ValueError với mã máy (`avatar_<khoá>`) để
    dashboard dịch ra câu cho người đọc.
    """
    if previous is None:
        avatar = {'shape': secrets.choice(SHAPES), 'palette': secrets.choice(PALETTES_MAC_DINH)}
    else:
        avatar = for_agent(previous, slug)
    if shape is not None:
        avatar['shape'] = _checked(shape, SHAPES, 'avatar_shape')
    if palette is not None:
        avatar['palette'] = _checked(palette, PALETTES, 'avatar_palette')
    if eye is not None:
        avatar['eye'] = _checked(eye, EYES, 'avatar_eye')
    if color is not None:
        avatar['color'] = _checked_color(color, 'avatar_color')
    if eye_color is not None:
        avatar['eyeColor'] = _checked_color(eye_color, 'avatar_eye_color')
    if eye_size is not None:
        size = _eye_size(eye_size)
        if size is None:
            raise ValueError('avatar_eye_size')
        avatar['eyeSize'] = size
    # Mã màu chỉ dùng cho ô tự chọn; ngoài trường hợp đó thì bỏ cho frontmatter gọn.
    if avatar.get('palette') == _CUSTOM:
        if 'color' not in avatar:
            raise ValueError('avatar_color')
    else:
        avatar.pop('color', None)
    if avatar.get('eye') == _CUSTOM:
        if 'eyeColor' not in avatar:
            raise ValueError('avatar_eye_color')
    else:
        avatar.pop('eyeColor', None)
    if avatar.get('eyeSize') == 1:
        del avatar['eyeSize']
    # image: None giữ như cũ, "none" hay "" gỡ ảnh (về hình Naota), tên ảnh có trong kho thì dùng.
    if image is None:
        return avatar
    if image in _REMOVE_IMAGE:
        avatar.pop('image', None)
    elif avatar_upload.hop_le(image):
        avatar['image'] = image
    else:
        raise ValueError('avatar_image')
    return avatar
