from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parent
BG = "#050505"
SURFACE = "#121212"
SURFACE_ALT = "#1A1A1A"
GOLD = "#DEAD49"
GOLD_SOFT = "#F6D98E"
SLATE = "#5D6978"
TEXT = "#F6F1E7"
TEXT_MUTED = "#C9BCA1"


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/bahnschrift.ttf",
    ]
    for candidate in candidates:
        path = Path(candidate)
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def make_mark(size: int) -> Image.Image:
    image = Image.new("RGBA", (size, size), BG)
    draw = ImageDraw.Draw(image)
    pad = int(size * 0.11)
    draw.rounded_rectangle(
        (pad, pad, size - pad, size - pad),
        radius=int(size * 0.22),
        fill=SURFACE,
        outline="#372A18",
        width=max(2, size // 96),
    )

    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow)
    shadow_draw.ellipse(
        (int(size * 0.22), int(size * 0.16), int(size * 0.80), int(size * 0.74)),
        fill=(222, 173, 73, 90),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(5, size // 70)))
    image.alpha_composite(shadow)

    stroke = max(12, size // 12)
    outer = (int(size * 0.20), int(size * 0.16), int(size * 0.82), int(size * 0.78))
    inner = (int(size * 0.34), int(size * 0.30), int(size * 0.68), int(size * 0.64))
    draw.arc(outer, start=38, end=224, fill=GOLD, width=stroke)
    draw.arc(outer, start=228, end=395, fill=SLATE, width=stroke)
    draw.ellipse(inner, fill=SURFACE_ALT)

    font = load_font(max(18, size // 8), bold=True)
    text = "GP"
    bbox = draw.textbbox((0, 0), text, font=font)
    draw.text(
        ((size - (bbox[2] - bbox[0])) / 2, (size - (bbox[3] - bbox[1])) / 2 - size * 0.02),
        text,
        font=font,
        fill=TEXT,
    )
    return image


def make_wordmark(width: int, height: int, include_subtitle: bool = True) -> Image.Image:
    image = Image.new("RGBA", (width, height), BG)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, width - 1, height - 1),
        radius=max(18, min(width, height) // 12),
        fill=BG,
        outline="#171717",
        width=2,
    )

    mark_size = min(height - 28, int(width * 0.25))
    image.alpha_composite(make_mark(mark_size), (18, (height - mark_size) // 2))

    title_x = 18 + mark_size + 18
    title_font = load_font(max(22, height // 4), bold=True)
    subtitle_font = load_font(max(12, height // 10), bold=False)
    title_y = max(12, height // 5)
    draw.text((title_x, title_y), "GlidePrep", font=title_font, fill=TEXT)

    if include_subtitle:
        draw.text(
            (title_x, title_y + max(30, height // 3)),
            "Clean + frame raw clips for delivery",
            font=subtitle_font,
            fill=TEXT_MUTED,
        )
    return image


def save_square(filename: str, size: int) -> None:
    make_mark(size).save(ROOT / filename)


def save_wide(filename: str, width: int, height: int, include_subtitle: bool = True) -> None:
    make_wordmark(width, height, include_subtitle=include_subtitle).save(ROOT / filename)


def main() -> None:
    save_square("glideprep-logo.png", 1024)
    save_square("StoreLogo.png", 50)
    save_square("Square44x44Logo.png", 44)
    save_square("Square71x71Logo.png", 71)
    save_square("Square150x150Logo.png", 150)
    save_square("Square310x310Logo.png", 310)
    save_square("LargeTile.png", 310)
    save_wide("Wide310x150Logo.png", 310, 150)
    save_wide("SplashScreen.png", 620, 300, include_subtitle=False)

    icon = make_mark(256)
    icon.save(
        ROOT / "glideprep.ico",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )


if __name__ == "__main__":
    main()
