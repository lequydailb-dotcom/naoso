#!/usr/bin/env python3
"""Dựng icon cho app desktop từ dashboard/icon-512.png.

    python packaging/make_icons.py

Ghi ra packaging/assets/naota.ico (bộ cài Windows và lối tắt), packaging/assets/naota.icns (gói app
macOS và icon ổ .dmg), một bản .icns trong "NAOTA.app" nằm sẵn trong kho, cùng các ảnh của trình cài
đặt Windows: wizard-<pct>.bmp (tấm dọc ở trang đầu và trang cuối) và wizard-small-<pct>.bmp (logo ở
góc các trang giữa), mỗi tỉ lệ màn hình mà Inno Setup chọn một bản. Các file ra đều được commit, nên
CI và người dùng không bao giờ cần Pillow cho việc này; chỉ chạy lại khi logo đổi."""

import shutil
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / 'dashboard' / 'icon-512.png'
OUT = ROOT / 'packaging' / 'assets'

# Cỡ ảnh trình cài của Inno Setup 6 ở 100%; nó chọn tỉ lệ gần nhất trong danh sách.
WIZ_BIG = (164, 314)
WIZ_SMALL = (55, 55)
SCALES = (100, 125, 150, 175, 200, 225, 250)
BG_DARK = (14, 17, 22)  # #0E1116, ô nền tối của logo như trong logo.svg
ACCENT = (252, 203, 29)  # #FCCB1D, chữ N vàng của logo
WHITE = (255, 255, 255)
FONT_CANDIDATES = (
    '/usr/share/fonts/opentype/inter/Inter-Bold.otf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
)
ICO_SIZES = [(side, side) for side in (16, 24, 32, 48, 64, 128, 256)]
TITLE = 'NAOSO'


def _font(size: int):
    found = next((Path(name) for name in FONT_CANDIDATES if Path(name).exists()), None)
    if found is None:
        return ImageFont.load_default()
    return ImageFont.truetype(str(found), size)


def _scaled(size: tuple, pct: int) -> tuple:
    return tuple(round(value * pct / 100) for value in size)


def _centered_mark(canvas: Image.Image, logo: Image.Image, side: int, top: int) -> None:
    mark = logo.resize((side, side), Image.LANCZOS)
    canvas.paste(mark, ((canvas.width - side) // 2, top), mark)


def _wizard_big(logo: Image.Image, pct: int) -> Image.Image:
    width, height = _scaled(WIZ_BIG, pct)
    panel = Image.new('RGB', (width, height), BG_DARK)
    pen = ImageDraw.Draw(panel)
    # Một vạch màu thương hiệu mảnh ở chân tấm ảnh.
    pen.rectangle([0, height - max(3, height // 80), width, height], fill=ACCENT)
    side = round(width * 0.70)
    top = round(height * 0.22)
    _centered_mark(panel, logo, side, top)
    font = _font(round(width * 0.15))
    left = (width - pen.textlength(TITLE, font=font)) / 2
    pen.text((left, top + side + round(height * 0.05)), TITLE, font=font, fill=WHITE)
    return panel


def _wizard_small(logo: Image.Image, pct: int) -> Image.Image:
    width, height = _scaled(WIZ_SMALL, pct)
    # Phần đầu trang của trình cài kiểu mới có nền trắng.
    corner = Image.new('RGB', (width, height), WHITE)
    side = round(width * 0.88)
    _centered_mark(corner, logo, side, (height - side) // 2)
    return corner


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    source = Image.open(SRC).convert('RGBA')
    ico, icns = OUT / 'naota.ico', OUT / 'naota.icns'
    source.save(ico, sizes=ICO_SIZES)
    source.save(icns)
    bundle = ROOT / 'NAOTA.app' / 'Contents' / 'Resources'
    bundle.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(icns, bundle / 'naota.icns')
    for pct in SCALES:
        _wizard_big(source, pct).save(OUT / f'wizard-{pct}.bmp')
        _wizard_small(source, pct).save(OUT / f'wizard-small-{pct}.bmp')
    print('wrote', ico, icns, f'and {2 * len(SCALES)} wizard pictures')


if __name__ == '__main__':
    main()
