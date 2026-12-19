#!/usr/bin/env python3
"""Vẽ logo, favicon và icon PWA của Naota từ hình linh vật.

    python tools/gen_logo.py

Linh vật là một khối tròn CAM ĐẶC có viền hổ phách nhạt rất mảnh, với hai mắt đen bầu dục đứng đang
LIẾC LÊN GÓC TRÊN BÊN PHẢI. Mắt lệch là cố ý: đặt chính giữa thì thành cái mặt cười vô hồn, còn liếc
đi thì nó trông như đang chú ý tới thứ gì đó.

Đây là dáng CHÂN DUNG, chỉ cho logo và favicon. Con pet ở mép màn hình (dashboard/pet.js) có mắt nhìn
theo con trỏ thật, nên lúc nghỉ nó nhìn thẳng chứ không đứng yên ở dáng này.

Vẽ BẰNG HÌNH HỌC thay vì nhúng ảnh: cỡ nào cũng sắc, và muốn đổi màu hay tỉ lệ chỉ cần sửa vài hằng
số ở đây rồi chạy lại. Pillow không khử răng cưa khi vẽ hình, nên vẽ to gấp nhiều lần rồi thu nhỏ.

Ghi ra:
  dashboard/logo.png      - logo chính, cũng là nguồn của /brand-logo và /favicon.ico
  dashboard/favicon.png
  dashboard/icon-192.png  - icon PWA (manifest.json)
  dashboard/icon-512.png

dashboard/pet.js vẽ lại đúng hình học này bằng SVG, nên đổi tỉ lệ ở đây thì sửa bên đó cho khớp."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / 'dashboard'

# Bảng màu "Hổ phách", tông mặc định của linh vật (khớp PALETTES.amber.sun trong pet.js).
BODY_COLOR = (242, 140, 40, 255)  # #F28C28
RIM_COLOR = (247, 201, 143, 255)  # #F7C98F
EYE_COLOR = (30, 30, 30, 255)  # #1E1E1E
CLEAR = (0, 0, 0, 0)

# Vẽ phóng to bấy nhiêu lần rồi thu nhỏ, để khử răng cưa.
SUPERSAMPLE = 8

# Mọi tỉ lệ tính theo cạnh ảnh vuông; giữ khớp với pet.js.
BODY_RADIUS = 0.425
RIM_RADIUS = 0.433  # viền nằm sát bên ngoài thân
RIM_WIDTH = 0.013

EYE_HALF_GAP = 0.078  # nửa khoảng cách giữa hai mắt
GAZE_X = 0.150  # cả cặp mắt dời sang phải
GAZE_Y = -0.125  # và dời lên trên
EYE_RADIUS_X = 0.037
EYE_RADIUS_Y = 0.092

OUTPUTS = (
    ('logo.png', 512),
    ('favicon.png', 64),
    ('icon-192.png', 192),
    ('icon-512.png', 512),
)


def _box(cx: float, cy: float, rx: float, ry: float) -> list:
    return [cx - rx, cy - ry, cx + rx, cy + ry]


def render(size: int) -> Image.Image:
    """Linh vật trên nền trong suốt, ảnh vuông cạnh `size` pixel."""
    canvas_size = size * SUPERSAMPLE
    canvas = Image.new('RGBA', (canvas_size, canvas_size), CLEAR)
    pen = ImageDraw.Draw(canvas)
    middle = canvas_size / 2

    def disc(radius: float, color) -> None:
        r = radius * canvas_size
        pen.ellipse(_box(middle, middle, r, r), fill=color)

    # Viền là hai đĩa lồng nhau chứ không dùng outline= của Pillow: nét outline dày theo số
    # pixel nguyên, ở cỡ nhỏ nó chỗ dày chỗ mỏng.
    disc(RIM_RADIUS + RIM_WIDTH / 2, RIM_COLOR)
    disc(RIM_RADIUS - RIM_WIDTH / 2, CLEAR)
    disc(BODY_RADIUS, BODY_COLOR)

    eye_y = middle + GAZE_Y * canvas_size
    for side in (-1, 1):
        eye_x = middle + (GAZE_X + side * EYE_HALF_GAP) * canvas_size
        pen.ellipse(
            _box(eye_x, eye_y, EYE_RADIUS_X * canvas_size, EYE_RADIUS_Y * canvas_size),
            fill=EYE_COLOR,
        )

    return canvas.resize((size, size), Image.LANCZOS)


def main() -> int:
    for filename, size in OUTPUTS:
        target = OUT_DIR / filename
        render(size).save(target)
        print(f'  {target.relative_to(ROOT)}  {size}x{size}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
