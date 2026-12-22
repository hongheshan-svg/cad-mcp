"""生成安装包图标（与托盘图标同款：蓝底圆角方块 + “CM”）：packaging/assets/icon.png / icon.ico / icon.icns。"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent / "assets"


def draw(size: int) -> Image.Image:
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    m, r = size * 4 // 64, size * 12 // 64
    d.rounded_rectangle((m, m, size - m, size - m), radius=r, fill="#1f5fa8", outline="white", width=max(1, size * 3 // 64))
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", size * 26 // 64)
    except OSError:
        try:
            font = ImageFont.truetype("Arial Bold.ttf", size * 26 // 64)
        except OSError:
            font = ImageFont.load_default(size * 26 // 64)
    d.text((size / 2, size / 2), "CM", fill="white", font=font, anchor="mm")
    return im


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    big = draw(1024)
    big.resize((512, 512), Image.LANCZOS).save(OUT / "icon.png")
    big.save(OUT / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    big.save(OUT / "icon.icns")
    print("icons ->", OUT)


if __name__ == "__main__":
    main()
