"""Rebuild the application icons on macOS with Python, Pillow and the system icon tools."""

from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
ICONS = ROOT / "assets" / "icons"
WEB = ROOT / "brain" / "app"
LANCZOS = Image.Resampling.LANCZOS


def mac_icon(image, temp):
    # Leave space for the Dock tile's shadow and match the native macOS inset.
    canvas = Image.new("RGBA", (1024, 1024))
    tile = image.resize((864, 864), LANCZOS)
    shadow = Image.new("L", canvas.size)
    shadow.paste(tile.getchannel("A"), (80, 90))
    canvas.putalpha(shadow.filter(ImageFilter.GaussianBlur(12)).point(lambda alpha: alpha // 4))
    canvas.alpha_composite(tile, (80, 78))

    iconset = temp / "second-brain.iconset"
    iconset.mkdir()
    for points in (16, 32, 128, 256, 512):
        for scale, suffix in ((1, ""), (2, "@2x")):
            pixels = points * scale
            canvas.resize((pixels, pixels), LANCZOS).save(iconset / f"icon_{points}x{points}{suffix}.png")
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(ICONS / "second-brain.icns")], check=True)


def main():
    with TemporaryDirectory() as name:
        temp = Path(name)
        png = temp / "second-brain.png"
        subprocess.run(["sips", "-s", "format", "png", str(ICONS / "second-brain.svg"),
                        "--out", str(png)], check=True)
        with Image.open(png) as source:
            image = source.convert("RGBA")
        mac_icon(image, temp)

        windows_sizes = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
        image.save(ICONS / "second-brain.ico", sizes=[(n, n) for n in windows_sizes])
        favicon = WEB / "public" / "favicon.ico"
        favicon.parent.mkdir(exist_ok=True)
        image.save(favicon, sizes=[(16, 16), (32, 32), (48, 48)], bitmap_format="bmp")
        shutil.copyfile(favicon, WEB / "dist" / favicon.name)


if __name__ == "__main__":
    main()
