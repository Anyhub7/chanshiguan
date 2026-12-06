"""品牌图形：程序图标与窗口图标，全部在内存中绘制，不依赖外部资源文件。"""

from __future__ import annotations

import io
import os

from PIL import Image, ImageDraw

BG = (15, 17, 21, 255)
CARD = (23, 26, 33, 255)
ACCENT = (74, 222, 128, 255)
ACCENT_DARK = (34, 197, 94, 255)
INK = (15, 17, 21, 255)


def make_image(size: int = 256) -> Image.Image:
    """画一只戴项圈的猫头，作为铲屎官的形象标记。"""
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    pad = size * 0.06
    draw.rounded_rectangle(
        (pad, pad, size - pad, size - pad), radius=size * 0.22, fill=CARD
    )

    # 耳朵
    ear_y = size * 0.30
    left = [(size * 0.26, ear_y + size * 0.10), (size * 0.30, size * 0.15),
            (size * 0.43, ear_y + size * 0.04)]
    right = [(size * 0.74, ear_y + size * 0.10), (size * 0.70, size * 0.15),
             (size * 0.57, ear_y + size * 0.04)]
    draw.polygon(left, fill=ACCENT)
    draw.polygon(right, fill=ACCENT)

    # 头
    draw.ellipse(
        (size * 0.22, size * 0.28, size * 0.78, size * 0.80), fill=ACCENT
    )

    # 眼睛
    eye_r = size * 0.045
    for cx in (size * 0.39, size * 0.61):
        draw.ellipse(
            (cx - eye_r, size * 0.47 - eye_r, cx + eye_r, size * 0.47 + eye_r),
            fill=INK,
        )

    # 鼻子
    draw.polygon(
        [
            (size * 0.50, size * 0.55),
            (size * 0.46, size * 0.60),
            (size * 0.54, size * 0.60),
        ],
        fill=ACCENT_DARK,
    )

    # 项圈
    draw.rounded_rectangle(
        (size * 0.30, size * 0.74, size * 0.70, size * 0.80),
        radius=size * 0.02,
        fill=ACCENT_DARK,
    )
    draw.ellipse(
        (size * 0.47, size * 0.77, size * 0.53, size * 0.85), fill=(250, 204, 21, 255)
    )
    return image


def save_ico(path: str) -> str:
    """生成多尺寸 .ico，供 PyInstaller 作为 exe 图标。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    image = make_image(256)
    image.save(
        path,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return path


def png_bytes(size: int = 64) -> bytes:
    buffer = io.BytesIO()
    make_image(size).save(buffer, format="PNG")
    return buffer.getvalue()