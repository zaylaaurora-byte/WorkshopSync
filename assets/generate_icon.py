"""Generate multi-size Windows app icon (assets/icon.ico) using Pillow."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw


def generate_icon(output_path: Path) -> None:
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Outer obsidian rounded badge
    pad = 8
    draw.rounded_rectangle(
        (pad, pad, size - pad, size - pad),
        radius=54,
        fill=(15, 23, 42, 255),
        outline=(56, 189, 248, 190),
        width=6,
    )

    # Inner vibrant blue gradient circle
    cx, cy = size // 2, size // 2
    r_outer = 90
    for r in range(r_outer, 0, -1):
        t = 1.0 - (r / r_outer)
        col = (
            int(29 + t * (56 - 29)),
            int(78 + t * (189 - 78)),
            int(216 + t * (248 - 216)),
            255,
        )
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)

    # Crisp white download arrow + tray bar
    # Vertical shaft
    draw.rounded_rectangle((cx - 14, 72, cx + 14, 146), radius=7, fill=(255, 255, 255, 255))
    # Arrow head
    draw.polygon(
        [(cx - 42, 130), (cx + 42, 130), (cx, 178)],
        fill=(255, 255, 255, 255),
    )
    # Tray base
    draw.rounded_rectangle((74, 184, 182, 202), radius=9, fill=(255, 255, 255, 240))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(
        output_path,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "icon.ico"
    generate_icon(out)
    print(f"Generated icon: {out}")
