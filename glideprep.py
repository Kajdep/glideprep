import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

import cv2
import customtkinter as ctk
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from tkinter import filedialog, messagebox
from tkinterdnd2 import COPY, DND_FILES, TkinterDnD


APP_NAME = "GlidePrep"
WINDOW_SIZE = "1200x980"
MIN_WINDOW_SIZE = (980, 820)
PREVIEW_SIZE = (820, 462)
RESULT_PREVIEW_SIZE = PREVIEW_SIZE
FRAME_SCALE_MIN = 0.5
FRAME_SCALE_MAX = 2.5
FRAME_SCALE_DEFAULT = 1.0
FRAME_ROTATION_MIN = -25.0
FRAME_ROTATION_MAX = 25.0
FRAME_ROTATION_DEFAULT = 0.0

COLORS = {
    "bg_primary": "#040404",
    "bg_secondary": "#111111",
    "bg_tertiary": "#181818",
    "primary": "#DEAD49",
    "primary_hover": "#F3C56A",
    "primary_soft": "#F6D98E",
    "text_primary": "#F6F1E7",
    "text_secondary": "#C9BCA1",
    "text_muted": "#8F8474",
    "border": "#372A18",
    "track": "#241A10",
    "success": "#41C87A",
    "error": "#FF6B6B",
}

ASPECT_PRESETS = {
    "Original": None,
    "9:16 Vertical": (1080, 1920),
    "1:1 Square": (1080, 1080),
    "16:9 Landscape": (1920, 1080),
    "4:5 Portrait": (1080, 1350),
}

FRAME_MODES = ["Smart Crop", "Blur Fill", "Matte Fit"]

@dataclass
class VideoInfo:
    duration: float
    width: int
    height: int
    has_audio: bool
    frame_rate: Optional[float]


@dataclass
class DetectionSummary:
    black_head_trim: float = 0.0
    black_tail_trim: float = 0.0
    freeze_head_trim: float = 0.0
    freeze_tail_trim: float = 0.0

    @property
    def suggested_trim_start(self) -> float:
        return max(self.black_head_trim, self.freeze_head_trim)

    @property
    def suggested_trim_end(self) -> float:
        return max(self.black_tail_trim, self.freeze_tail_trim)

    def describe(self) -> str:
        parts: list[str] = []
        if self.black_head_trim > 0:
            parts.append(f"black head {self.black_head_trim:.2f}s")
        if self.black_tail_trim > 0:
            parts.append(f"black tail {self.black_tail_trim:.2f}s")
        if self.freeze_head_trim > 0:
            parts.append(f"freeze head {self.freeze_head_trim:.2f}s")
        if self.freeze_tail_trim > 0:
            parts.append(f"freeze tail {self.freeze_tail_trim:.2f}s")
        return ", ".join(parts) if parts else "No dead edges detected."


@dataclass
class RenderConfig:
    input_path: Path
    output_path: Path
    trim_start: float
    trim_end: float
    aspect_preset: str
    frame_mode: str
    anchor_x: float
    anchor_y: float
    frame_scale: float
    frame_rotation: float
    has_audio: bool


@dataclass
class PreviewInteraction:
    canvas_box: tuple[int, int, int, int]
    source_box: tuple[int, int, int, int]
    visible_box: tuple[int, int, int, int]


def ui_font(size: int, weight: str = "normal"):
    return ("Space Grotesk", size, weight)


def mono_font(size: int, weight: str = "normal"):
    return ("JetBrains Mono", size, weight)


def format_seconds(seconds: float) -> str:
    total = max(0.0, float(seconds))
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    secs = total % 60
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:05.2f}"
    return f"{minutes:02d}:{secs:05.2f}"


def clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def shorten_middle(text: str, max_length: int = 52) -> str:
    if len(text) <= max_length:
        return text
    lead = max(8, (max_length - 3) // 2)
    tail = max(8, max_length - 3 - lead)
    return f"{text[:lead]}...{text[-tail:]}"


def describe_orientation(width: int, height: int) -> str:
    if width > height:
        return "Landscape"
    if height > width:
        return "Portrait"
    return "Square"


def compact_path_text(path: Path) -> str:
    parent = path.parent.name or str(path.parent)
    return f"{parent} | {shorten_middle(path.name, 56)}"


def effective_frame_scale(frame_mode: str, requested_scale: float) -> float:
    bounded = clamp(requested_scale, FRAME_SCALE_MIN, FRAME_SCALE_MAX)
    if frame_mode == "Smart Crop":
        return max(1.0, bounded)
    return bounded


def safe_float(value: str, field_name: str) -> float:
    try:
        parsed = float(value.strip())
    except ValueError as exc:
        raise ValueError(f"Enter a valid number for {field_name}.") from exc
    if parsed < 0:
        raise ValueError(f"{field_name} cannot be negative.")
    return parsed


def subprocess_window_kwargs() -> dict:
    if os.name != "nt":
        return {}

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return {
        "startupinfo": startupinfo,
        "creationflags": subprocess.CREATE_NO_WINDOW,
    }


def load_brand_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "C:/Users/kajal/AppData/Local/Microsoft/Windows/Fonts/SpaceGrotesk-VariableFont_wght.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/bahnschrift.ttf",
    ]
    for candidate in candidates:
        path = Path(candidate)
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def fit_image(image: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    target_w, target_h = target_size
    canvas = Image.new("RGBA", target_size, COLORS["bg_secondary"])
    if image.width <= 0 or image.height <= 0:
        return canvas

    scale = min(target_w / image.width, target_h / image.height)
    resized = image.resize(
        (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
        Image.Resampling.LANCZOS,
    )
    x = (target_w - resized.width) // 2
    y = (target_h - resized.height) // 2
    canvas.alpha_composite(resized, (x, y))
    return canvas


def fit_dimensions(width: float, height: float, max_width: float, max_height: float) -> tuple[int, int]:
    if width <= 0 or height <= 0 or max_width <= 0 or max_height <= 0:
        return (1, 1)
    scale = min(max_width / width, max_height / height)
    return (
        max(1, int(round(width * scale))),
        max(1, int(round(height * scale))),
    )


def cover_dimensions(width: float, height: float, target_width: float, target_height: float) -> tuple[int, int]:
    if width <= 0 or height <= 0 or target_width <= 0 or target_height <= 0:
        return (1, 1)
    scale = max(target_width / width, target_height / height)
    return (
        max(1, int(round(width * scale))),
        max(1, int(round(height * scale))),
    )


def normalized_offset_expression(total_expression: str, size_expression: str, ratio: float) -> str:
    free_space = f"({total_expression}-{size_expression})"
    if ratio <= 0.0001:
        return "0"
    if ratio >= 0.9999:
        return free_space
    return f"{free_space}*{ratio:.6f}"


def build_preview_image(frame: Optional[Image.Image], title: str, subtitle: str, footer: str = "") -> Image.Image:
    base = Image.new("RGBA", PREVIEW_SIZE, COLORS["bg_secondary"])
    if frame is not None:
        base.alpha_composite(fit_image(frame.convert("RGBA"), PREVIEW_SIZE))
    else:
        draw = ImageDraw.Draw(base)
        draw.rounded_rectangle((24, 24, PREVIEW_SIZE[0] - 24, PREVIEW_SIZE[1] - 24), radius=26, fill=COLORS["bg_tertiary"], outline=COLORS["border"], width=2)

    overlay = Image.new("RGBA", PREVIEW_SIZE, (0, 0, 0, 0))
    overlay_draw = ImageDraw.Draw(overlay)
    overlay_draw.rounded_rectangle((22, 20, 220, 62), radius=20, fill=(17, 17, 17, 230), outline=(55, 42, 24, 255), width=1)
    overlay_draw.rounded_rectangle((22, PREVIEW_SIZE[1] - 82, PREVIEW_SIZE[0] - 22, PREVIEW_SIZE[1] - 22), radius=24, fill=(0, 0, 0, 188))
    base.alpha_composite(overlay)

    draw = ImageDraw.Draw(base)
    title_font = load_brand_font(18, bold=True)
    subtitle_font = load_brand_font(14, bold=False)
    footer_font = load_brand_font(13, bold=False)
    draw.text((40, 31), title, font=title_font, fill=COLORS["primary_soft"])
    draw.text((38, PREVIEW_SIZE[1] - 74), subtitle, font=subtitle_font, fill=COLORS["text_primary"])
    if footer:
        draw.text((38, PREVIEW_SIZE[1] - 48), footer, font=footer_font, fill=COLORS["text_secondary"])
    return base


def build_framing_preview_image(
    frame: Optional[Image.Image],
    source_size: tuple[int, int],
    aspect_preset: str,
    frame_mode: str,
    anchor_x: float,
    anchor_y: float,
    frame_scale: float,
    frame_rotation: float,
) -> tuple[Image.Image, Optional[PreviewInteraction]]:
    if frame is None:
        image = build_preview_image(
            None,
            "Framing Preview",
            "Load a clip to position the cleaned frame visually.",
            footer="Move it, scale it, rotate it.",
        )
        return image, None

    source_w, source_h = source_size
    content_left, content_top = 28, 78
    content_right, content_bottom = PREVIEW_SIZE[0] - 28, PREVIEW_SIZE[1] - 98
    content_w = content_right - content_left
    content_h = content_bottom - content_top

    base = Image.new("RGBA", PREVIEW_SIZE, COLORS["bg_secondary"])
    draw = ImageDraw.Draw(base)
    draw.rounded_rectangle(
        (content_left, content_top, content_right, content_bottom),
        radius=28,
        fill=COLORS["bg_tertiary"],
        outline=COLORS["border"],
        width=2,
    )

    interaction: Optional[PreviewInteraction] = None
    anchor_x = clamp(anchor_x, 0.0, 1.0)
    anchor_y = clamp(anchor_y, 0.0, 1.0)
    frame_scale = effective_frame_scale(frame_mode, frame_scale)
    frame_rotation = clamp(frame_rotation, FRAME_ROTATION_MIN, FRAME_ROTATION_MAX)

    if ASPECT_PRESETS[aspect_preset] is None:
        fitted = frame.resize(fit_dimensions(source_w, source_h, content_w, content_h), Image.Resampling.LANCZOS)
        image_left = content_left + (content_w - fitted.width) // 2
        image_top = content_top + (content_h - fitted.height) // 2
        base.alpha_composite(fitted.convert("RGBA"), (image_left, image_top))
        draw.rounded_rectangle(
            (image_left, image_top, image_left + fitted.width, image_top + fitted.height),
            radius=24,
            outline=COLORS["primary_soft"],
            width=3,
        )
    else:
        target_w, target_h = ASPECT_PRESETS[aspect_preset] or (source_w, source_h)
        canvas_w, canvas_h = fit_dimensions(target_w, target_h, content_w, content_h)
        canvas_left = content_left + (content_w - canvas_w) // 2
        canvas_top = content_top + (content_h - canvas_h) // 2
        canvas_box = (canvas_left, canvas_top, canvas_left + canvas_w, canvas_top + canvas_h)
        canvas_image = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))

        if frame_mode == "Blur Fill":
            bg = frame.resize(cover_dimensions(source_w, source_h, canvas_w, canvas_h), Image.Resampling.LANCZOS)
            bg = bg.filter(ImageFilter.GaussianBlur(radius=24))
            bg = Image.blend(bg.convert("RGBA"), Image.new("RGBA", bg.size, COLORS["bg_secondary"]), 0.35)
            bg_left = (bg.width - canvas_w) // 2
            bg_top = (bg.height - canvas_h) // 2
            canvas_image.alpha_composite(bg.crop((bg_left, bg_top, bg_left + canvas_w, bg_top + canvas_h)), (0, 0))
            base_source_w, base_source_h = fit_dimensions(source_w, source_h, canvas_w, canvas_h)
        elif frame_mode == "Matte Fit":
            ImageDraw.Draw(canvas_image).rounded_rectangle((0, 0, canvas_w, canvas_h), radius=28, fill="#000000")
            base_source_w, base_source_h = fit_dimensions(source_w, source_h, canvas_w, canvas_h)
        else:
            bg = frame.resize(cover_dimensions(source_w, source_h, canvas_w, canvas_h), Image.Resampling.LANCZOS)
            bg = Image.blend(bg.convert("RGBA"), Image.new("RGBA", bg.size, "#050505"), 0.55)
            bg_left = (bg.width - canvas_w) // 2
            bg_top = (bg.height - canvas_h) // 2
            canvas_image.alpha_composite(bg.crop((bg_left, bg_top, bg_left + canvas_w, bg_top + canvas_h)), (0, 0))
            base_source_w, base_source_h = cover_dimensions(source_w, source_h, canvas_w, canvas_h)

        transformed = frame.resize(
            (
                max(1, int(round(base_source_w * frame_scale))),
                max(1, int(round(base_source_h * frame_scale))),
            ),
            Image.Resampling.LANCZOS,
        ).convert("RGBA")
        if abs(frame_rotation) > 0.01:
            transformed = transformed.rotate(
                frame_rotation,
                resample=Image.Resampling.BICUBIC,
                expand=True,
                fillcolor=(0, 0, 0, 0),
            )

        source_left = int(round((canvas_w - transformed.width) * anchor_x))
        source_top = int(round((canvas_h - transformed.height) * anchor_y))
        source_box = (
            canvas_left + source_left,
            canvas_top + source_top,
            canvas_left + source_left + transformed.width,
            canvas_top + source_top + transformed.height,
        )

        canvas_image.paste(transformed, (source_left, source_top), transformed)
        base.alpha_composite(canvas_image, (canvas_left, canvas_top))

        draw.rounded_rectangle(canvas_box, radius=28, outline=COLORS["border"], width=2)
        visible_box = (
            max(canvas_left, source_box[0]),
            max(canvas_top, source_box[1]),
            min(canvas_box[2], source_box[2]),
            min(canvas_box[3], source_box[3]),
        )
        if visible_box[2] - visible_box[0] > 18 and visible_box[3] - visible_box[1] > 18:
            draw.rounded_rectangle(visible_box, radius=22, outline=COLORS["primary"], width=4)
            handle_radius = 6
            for handle_x, handle_y in [
                (visible_box[0], visible_box[1]),
                (visible_box[2], visible_box[1]),
                (visible_box[0], visible_box[3]),
                (visible_box[2], visible_box[3]),
            ]:
                draw.ellipse(
                    (
                        handle_x - handle_radius,
                        handle_y - handle_radius,
                        handle_x + handle_radius,
                        handle_y + handle_radius,
                    ),
                    fill=COLORS["primary_soft"],
                    outline=COLORS["bg_primary"],
                    width=2,
                )

        tag_box = (canvas_left + 14, canvas_top + 14, canvas_left + 208, canvas_top + 46)
        draw.rounded_rectangle(tag_box, radius=14, fill=(4, 4, 4, 220), outline=(55, 42, 24, 255), width=1)
        tag_text = "Move + Scale Source"
        if frame_mode == "Smart Crop":
            tag_text = "Position Crop Source"
        draw.text((tag_box[0] + 12, tag_box[1] + 8), tag_text, font=load_brand_font(14, bold=True), fill=COLORS["primary_soft"])
        interaction = PreviewInteraction(canvas_box=canvas_box, source_box=source_box, visible_box=visible_box)
        footer = "Drag to move. Drag a corner to scale. Rotation is above."

    overlay = Image.new("RGBA", PREVIEW_SIZE, (0, 0, 0, 0))
    overlay_draw = ImageDraw.Draw(overlay)
    overlay_draw.rounded_rectangle((22, 20, 234, 62), radius=20, fill=(17, 17, 17, 230), outline=(55, 42, 24, 255), width=1)
    overlay_draw.rounded_rectangle((22, PREVIEW_SIZE[1] - 82, PREVIEW_SIZE[0] - 22, PREVIEW_SIZE[1] - 22), radius=24, fill=(0, 0, 0, 196))
    base.alpha_composite(overlay)
    draw = ImageDraw.Draw(base)
    draw.text((40, 31), "Framing Preview", font=load_brand_font(18, bold=True), fill=COLORS["primary_soft"])
    draw.text(
        (38, PREVIEW_SIZE[1] - 74),
        f"{aspect_preset}  |  {frame_mode}  |  {int(round(frame_scale * 100))}%  |  {int(round(frame_rotation))}°",
        font=load_brand_font(14, bold=False),
        fill=COLORS["text_primary"],
    )
    draw.text((38, PREVIEW_SIZE[1] - 48), footer, font=load_brand_font(13, bold=False), fill=COLORS["text_secondary"])
    return base, interaction


def extract_frame(path: Path, timestamp: float) -> Optional[Image.Image]:
    capture = cv2.VideoCapture(str(path))
    try:
        capture.set(cv2.CAP_PROP_POS_MSEC, max(0.0, timestamp) * 1000.0)
        success, frame = capture.read()
        if not success:
            return None
        return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    finally:
        capture.release()


def _binary_filenames(binary_name: str) -> list[str]:
    if os.name == "nt":
        return [f"{binary_name}.exe", binary_name]
    return [binary_name]


def _iter_binary_roots() -> list[Path]:
    roots: list[Path] = []

    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(Path(meipass).resolve())

    script_dir = Path(__file__).resolve().parent
    roots.extend([script_dir, *script_dir.parents])

    for env_key in ("GLIDEPREP_FFMPEG_DIR", "FFMPEG_DIR", "FFMPEG_ROOT"):
        raw_value = os.environ.get(env_key)
        if raw_value:
            roots.append(Path(raw_value))

    unique_roots: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        normalized = root.resolve()
        if normalized.exists() and normalized not in seen:
            unique_roots.append(normalized)
            seen.add(normalized)
    return unique_roots


@lru_cache(maxsize=None)
def resolve_binary(binary_name: str) -> str:
    explicit_env = os.environ.get(f"{binary_name.upper()}_PATH")
    if explicit_env:
        candidate = Path(explicit_env).expanduser()
        if candidate.exists():
            return str(candidate.resolve())

    for filename in _binary_filenames(binary_name):
        located = shutil.which(filename)
        if located:
            return located

    relative_candidates = [
        Path("ffmpeg") / "bin",
        Path("tools") / "ffmpeg" / "bin",
        Path("vendor") / "ffmpeg" / "bin",
        Path("bin"),
    ]

    for root in _iter_binary_roots():
        for folder in relative_candidates:
            for filename in _binary_filenames(binary_name):
                candidate = root / folder / filename
                if candidate.exists():
                    return str(candidate.resolve())

    raise FileNotFoundError(
        f"Could not find {binary_name}. Install FFmpeg and add it to PATH, or set "
        f"{binary_name.upper()}_PATH / GLIDEPREP_FFMPEG_DIR."
    )


def run_ffprobe_json(input_path: Path, ffprobe_path: str) -> dict:
    command = [
        ffprobe_path,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=index,codec_type,width,height,r_frame_rate",
        "-of",
        "json",
        str(input_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False, **subprocess_window_kwargs())
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "ffprobe failed.")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Unable to parse ffprobe JSON output.") from exc


def probe_video(input_path: Path, ffprobe_path: str) -> VideoInfo:
    payload = run_ffprobe_json(input_path, ffprobe_path)
    duration = float(payload.get("format", {}).get("duration", 0) or 0)
    if duration <= 0:
        raise RuntimeError("ffprobe returned a non-positive duration.")

    width = 0
    height = 0
    frame_rate: Optional[float] = None
    has_audio = False

    for stream in payload.get("streams", []):
        codec_type = stream.get("codec_type")
        if codec_type == "video" and not width:
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            rate_text = stream.get("r_frame_rate")
            if rate_text and rate_text != "0/0":
                try:
                    num, den = rate_text.split("/", 1)
                    frame_rate = float(num) / float(den)
                except (ValueError, ZeroDivisionError):
                    frame_rate = None
        elif codec_type == "audio":
            has_audio = True

    if width <= 0 or height <= 0:
        raise RuntimeError("No video stream was found in the selected file.")

    return VideoInfo(
        duration=duration,
        width=width,
        height=height,
        has_audio=has_audio,
        frame_rate=frame_rate,
    )


def parse_black_segments(log_text: str) -> list[tuple[float, float]]:
    segments: list[tuple[float, float]] = []
    pattern = re.compile(
        r"black_start:(?P<start>-?\d+(?:\.\d+)?)\s+black_end:(?P<end>-?\d+(?:\.\d+)?)"
    )
    for match in pattern.finditer(log_text):
        start = float(match.group("start"))
        end = float(match.group("end"))
        if end > start >= 0:
            segments.append((start, end))
    return segments


def parse_freeze_segments(log_text: str, fallback_end: Optional[float] = None) -> list[tuple[float, float]]:
    segments: list[tuple[float, float]] = []
    start_pattern = re.compile(r"freeze_start:\s*(?P<start>-?\d+(?:\.\d+)?)")
    end_pattern = re.compile(r"freeze_end:\s*(?P<end>-?\d+(?:\.\d+)?)")
    open_start: Optional[float] = None

    for raw_line in log_text.splitlines():
        start_match = start_pattern.search(raw_line)
        if start_match:
            open_start = float(start_match.group("start"))
            continue
        end_match = end_pattern.search(raw_line)
        if end_match and open_start is not None:
            end = float(end_match.group("end"))
            if end > open_start >= 0:
                segments.append((open_start, end))
            open_start = None

    if open_start is not None and fallback_end is not None and fallback_end > open_start:
        segments.append((open_start, fallback_end))

    return segments


def run_detection_filter(input_path: Path, ffmpeg_path: str, filter_expression: str) -> str:
    command = [
        ffmpeg_path,
        "-hide_banner",
        "-i",
        str(input_path),
        "-vf",
        filter_expression,
        "-an",
        "-f",
        "null",
        "NUL" if os.name == "nt" else "/dev/null",
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False, **subprocess_window_kwargs())
    return (result.stdout or "") + "\n" + (result.stderr or "")


def analyze_video(input_path: Path, ffmpeg_path: str, ffprobe_path: str) -> tuple[VideoInfo, DetectionSummary]:
    info = probe_video(input_path, ffprobe_path)
    black_log = run_detection_filter(input_path, ffmpeg_path, "blackdetect=d=0.08:pix_th=0.10")
    freeze_log = run_detection_filter(input_path, ffmpeg_path, "freezedetect=n=0.002:d=0.35")

    black_segments = parse_black_segments(black_log)
    freeze_segments = parse_freeze_segments(freeze_log, fallback_end=info.duration)

    edge_window = min(3.0, max(0.8, info.duration * 0.15))
    edge_epsilon = min(0.3, max(0.1, info.duration * 0.01))
    head_limit = max(1.0, edge_window + edge_epsilon)
    tail_start_limit = max(0.0, info.duration - head_limit)

    summary = DetectionSummary()

    for start, end in black_segments:
        if start <= edge_epsilon and end <= head_limit:
            summary.black_head_trim = max(summary.black_head_trim, end)
        if end >= info.duration - edge_epsilon and start >= tail_start_limit:
            summary.black_tail_trim = max(summary.black_tail_trim, info.duration - start)

    for start, end in freeze_segments:
        if start <= edge_epsilon and end <= head_limit:
            summary.freeze_head_trim = max(summary.freeze_head_trim, end)
        if end >= info.duration - edge_epsilon and start >= tail_start_limit:
            summary.freeze_tail_trim = max(summary.freeze_tail_trim, info.duration - start)

    safe_total_trim = info.duration - 0.25
    total_trim = summary.suggested_trim_start + summary.suggested_trim_end
    if total_trim >= safe_total_trim and total_trim > 0:
        scale = safe_total_trim / total_trim
        summary.black_head_trim *= scale
        summary.freeze_head_trim *= scale
        summary.black_tail_trim *= scale
        summary.freeze_tail_trim *= scale

    return info, summary


def crop_offset_expressions(anchor_x: float, anchor_y: float) -> tuple[str, str]:
    return (
        normalized_offset_expression("iw", "ow", clamp(anchor_x, 0.0, 1.0)),
        normalized_offset_expression("ih", "oh", clamp(anchor_y, 0.0, 1.0)),
    )


def pad_offset_expressions(anchor_x: float, anchor_y: float) -> tuple[str, str]:
    return (
        normalized_offset_expression("ow", "iw", clamp(anchor_x, 0.0, 1.0)),
        normalized_offset_expression("oh", "ih", clamp(anchor_y, 0.0, 1.0)),
    )


def overlay_offset_expressions(anchor_x: float, anchor_y: float) -> tuple[str, str]:
    return (
        normalized_offset_expression("W", "w", clamp(anchor_x, 0.0, 1.0)),
        normalized_offset_expression("H", "h", clamp(anchor_y, 0.0, 1.0)),
    )


def scaled_dimension_expression(input_expression: str, scale_factor: float, minimum_value: int = 2) -> str:
    return f"max({minimum_value},trunc(({input_expression})*{scale_factor:.6f}/2)*2)"


def rotate_filter_segment(frame_rotation: float) -> str:
    angle = clamp(frame_rotation, FRAME_ROTATION_MIN, FRAME_ROTATION_MAX)
    if abs(angle) <= 0.01:
        return ""
    radians = angle * 3.141592653589793 / 180.0
    return f",format=rgba,rotate={radians:.10f}:fillcolor=black@0:ow=rotw(iw):oh=roth(ih)"


def build_video_filter(
    aspect_preset: str,
    frame_mode: str,
    anchor_x: float,
    anchor_y: float,
    frame_scale: float,
    frame_rotation: float,
) -> str:
    preset = ASPECT_PRESETS[aspect_preset]
    if preset is None:
        return "[0:v]setsar=1,format=yuv420p[vout]"

    target_w, target_h = preset
    target_aspect = target_w / target_h
    crop_x, crop_y = crop_offset_expressions(anchor_x, anchor_y)
    overlay_x, overlay_y = overlay_offset_expressions(anchor_x, anchor_y)
    frame_scale = effective_frame_scale(frame_mode, frame_scale)
    rotate_segment = rotate_filter_segment(frame_rotation)

    if frame_mode == "Smart Crop":
        return (
            f"[0:v]scale=w='if(gt(a,{target_aspect:.8f}),-2,{target_w})':"
            f"h='if(gt(a,{target_aspect:.8f}),{target_h},-2)',"
            f"scale=w='{scaled_dimension_expression('iw', frame_scale, target_w)}':"
            f"h='{scaled_dimension_expression('ih', frame_scale, target_h)}'"
            f"{rotate_segment},"
            f"crop={target_w}:{target_h}:{crop_x}:{crop_y},"
            "setsar=1,format=yuv420p[vout]"
        )

    if frame_mode == "Matte Fit":
        return (
            f"color=c=black:s={target_w}x{target_h}[bg];"
            f"[0:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
            f"scale=w='{scaled_dimension_expression('iw', frame_scale)}':"
            f"h='{scaled_dimension_expression('ih', frame_scale)}'"
            f"{rotate_segment}[fit];"
            f"[bg][fit]overlay={overlay_x}:{overlay_y},setsar=1,format=yuv420p[vout]"
        )

    return (
        f"[0:v]split=2[bg][fg];"
        f"[bg]scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
        f"crop={target_w}:{target_h},gblur=sigma=28[blurred];"
        f"[fg]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
        f"scale=w='{scaled_dimension_expression('iw', frame_scale)}':"
        f"h='{scaled_dimension_expression('ih', frame_scale)}'"
        f"{rotate_segment}[fit];"
        f"[blurred][fit]overlay={overlay_x}:{overlay_y},setsar=1,format=yuv420p[vout]"
    )


def build_render_command(config: RenderConfig, ffmpeg_path: str, output_seconds: float) -> list[str]:
    video_filter = build_video_filter(
        config.aspect_preset,
        config.frame_mode,
        config.anchor_x,
        config.anchor_y,
        config.frame_scale,
        config.frame_rotation,
    )
    command = [
        ffmpeg_path,
        "-y",
        "-hide_banner",
        "-ss",
        f"{config.trim_start:.6f}",
        "-t",
        f"{output_seconds:.6f}",
        "-i",
        str(config.input_path),
        "-filter_complex",
        video_filter,
        "-map",
        "[vout]",
    ]
    if config.has_audio:
        command.extend(["-map", "0:a?"])

    command.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
        ]
    )

    if config.has_audio:
        command.extend(["-c:a", "aac", "-b:a", "192k"])
    else:
        command.append("-an")

    command.extend(["-movflags", "+faststart", str(config.output_path)])
    return command


def render_video(
    config: RenderConfig,
    source_duration: float,
    ffmpeg_path: str,
    log_callback,
    progress_callback,
) -> None:
    output_seconds = source_duration - config.trim_start - config.trim_end
    if output_seconds <= 0.25:
        raise RuntimeError("The applied trim settings remove the entire clip. Reduce the trims and try again.")

    stream_command = build_render_command(config, ffmpeg_path, output_seconds)
    stream_command[1:1] = ["-progress", "pipe:1", "-nostats", "-loglevel", "error"]

    log_callback("Running export command:")
    log_callback(" ".join(stream_command))

    process = subprocess.Popen(
        stream_command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        **subprocess_window_kwargs(),
    )
    output_lines: list[str] = []
    try:
        assert process.stdout is not None
        for raw_line in process.stdout:
            line = raw_line.strip()
            if not line:
                continue
            output_lines.append(line)
            if line.startswith("out_time_ms="):
                try:
                    out_time = int(line.split("=", 1)[1]) / 1_000_000.0
                    ratio = min(1.0, max(0.0, out_time / output_seconds))
                    progress_callback(ratio)
                except ValueError:
                    pass
            elif line.startswith("progress=") and line.endswith("end"):
                progress_callback(1.0)
            else:
                log_callback(f"[ffmpeg] {line}")
    finally:
        return_code = process.wait()

    if return_code != 0:
        excerpt = "\n".join(output_lines[-40:]) or f"FFmpeg failed with exit code {return_code}."
        raise RuntimeError(excerpt)


class GlidePrepApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()

        TkinterDnD._require(self)
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title(APP_NAME)
        self.geometry(WINDOW_SIZE)
        self.minsize(*MIN_WINDOW_SIZE)
        self.configure(fg_color=COLORS["bg_primary"])

        self.video_path: Optional[Path] = None
        self.output_path: Optional[Path] = None
        self.video_info: Optional[VideoInfo] = None
        self.detection_summary = DetectionSummary()
        self.worker_thread: Optional[threading.Thread] = None
        self.mode = "idle"
        self.ffmpeg_path: Optional[str] = None
        self.ffprobe_path: Optional[str] = None
        self.source_preview_frame: Optional[Image.Image] = None
        self.input_preview_image: Optional[ctk.CTkImage] = None
        self.frame_preview_image: Optional[ctk.CTkImage] = None
        self.result_preview_image: Optional[ctk.CTkImage] = None
        self.frame_preview_state: Optional[PreviewInteraction] = None
        self.frame_drag_active = False
        self.frame_drag_offset = (0, 0)
        self.frame_drag_mode = "move"
        self.frame_drag_center = (0.0, 0.0)
        self.frame_drag_start_scale = FRAME_SCALE_DEFAULT
        self.frame_drag_source_size = (1.0, 1.0)
        self.frame_drag_start_distance = 1.0
        self.anchor_x = 0.5
        self.anchor_y = 0.5
        self.frame_scale = FRAME_SCALE_DEFAULT
        self.frame_rotation = FRAME_ROTATION_DEFAULT
        self.pending_result_dir: Optional[Path] = None
        self.pending_result_path: Optional[Path] = None
        self.saved_result_path: Optional[Path] = None
        self.source_preview_time = 0.0
        self.source_preview_duration = 0.0
        self.source_preview_job: Optional[str] = None
        self.source_preview_playing = False
        self.result_preview_time = 0.0
        self.result_preview_duration = 0.0
        self.result_preview_job: Optional[str] = None
        self.result_preview_playing = False

        self.input_path_var = ctk.StringVar(value="Drop a clip here or choose one from disk.")
        self.input_folder_var = ctk.StringVar(value="Ready for a source clip.")
        self.metadata_var = ctk.StringVar(value="Duration -- | Resolution -- | Audio --")
        self.analysis_var = ctk.StringVar(value="Select a video to analyze clip edges.")
        self.output_path_var = ctk.StringVar(value="No save destination selected")
        self.frame_preview_meta_var = ctk.StringVar(value="Drag to move. Drag a corner to scale. Rotation is above.")
        self.frame_scale_var = ctk.StringVar(value="100%")
        self.frame_rotation_var = ctk.StringVar(value="0°")
        self.result_meta_var = ctk.StringVar(value="Preview ready area.")
        self.status_var = ctk.StringVar(value="Ready")
        self.trim_start_var = ctk.StringVar(value="0.0")
        self.trim_end_var = ctk.StringVar(value="0.0")
        self.aspect_var = ctk.StringVar(value="9:16 Vertical")
        self.frame_mode_var = ctk.StringVar(value="Blur Fill")
        self.use_black_head_var = ctk.BooleanVar(value=True)
        self.use_black_tail_var = ctk.BooleanVar(value=True)
        self.use_freeze_head_var = ctk.BooleanVar(value=True)
        self.use_freeze_tail_var = ctk.BooleanVar(value=True)

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()
        self._build_body()
        self._set_input_placeholder()
        self._set_frame_preview_placeholder()
        self._set_result_placeholder()
        self.aspect_var.trace_add("write", lambda *_: self._handle_framing_settings_change())
        self.frame_mode_var.trace_add("write", lambda *_: self._handle_framing_settings_change())
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=28, pady=(26, 16))
        header.grid_columnconfigure(0, weight=1)

        left = ctk.CTkFrame(header, fg_color="transparent")
        left.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            left,
            text="DESKTOP CLIP PREP UTILITY",
            font=ui_font(11, "bold"),
            text_color=COLORS["primary_soft"],
            fg_color=COLORS["bg_tertiary"],
            corner_radius=18,
            padx=14,
            pady=7,
        ).grid(row=0, column=0, sticky="w")

        brand_row = ctk.CTkFrame(left, fg_color="transparent")
        brand_row.grid(row=1, column=0, sticky="w", pady=(16, 0))

        logo_tile = ctk.CTkFrame(
            brand_row,
            width=74,
            height=74,
            fg_color=COLORS["bg_secondary"],
            corner_radius=24,
            border_width=1,
            border_color=COLORS["border"],
        )
        logo_tile.pack(side="left")
        logo_tile.pack_propagate(False)
        ctk.CTkLabel(
            logo_tile,
            text="G",
            font=ui_font(34, "bold"),
            text_color=COLORS["primary_soft"],
        ).pack(expand=True)

        title_block = ctk.CTkFrame(brand_row, fg_color="transparent")
        title_block.pack(side="left", padx=(18, 0))
        ctk.CTkLabel(
            title_block,
            text=APP_NAME,
            font=ui_font(38, "bold"),
            text_color=COLORS["text_primary"],
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_block,
            text="Clean rough clip edges and reframe raw footage for every platform.",
            font=ui_font(15),
            text_color=COLORS["text_secondary"],
        ).pack(anchor="w", pady=(4, 0))

        ctk.CTkLabel(
            left,
            text="Auto-detect black frames, trim frozen tails, then crop, blur-fill, or matte-fit for delivery.",
            font=ui_font(13),
            text_color=COLORS["text_muted"],
        ).grid(row=2, column=0, sticky="w", pady=(10, 0))

    def _build_body(self) -> None:
        self.body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.body.grid(row=1, column=0, sticky="nsew", padx=28, pady=(0, 28))
        self.body.grid_columnconfigure(0, weight=1)

        self._build_input_section(self.body, 0)
        self._build_analysis_section(self.body, 1)
        self._build_settings_section(self.body, 2)
        self._build_output_section(self.body, 3)
        self._build_action_section(self.body, 4)
        self._build_result_section(self.body, 5)

    def _create_card(self, parent, row: int, title: str, subtitle: str) -> ctk.CTkFrame:
        card = ctk.CTkFrame(
            parent,
            fg_color=COLORS["bg_secondary"],
            corner_radius=24,
            border_width=1,
            border_color=COLORS["border"],
        )
        card.grid(row=row, column=0, sticky="ew", pady=(0, 18))
        card.grid_columnconfigure(0, weight=1)

        header = ctk.CTkFrame(card, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=22, pady=(18, 8))
        header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            header,
            text=title,
            font=ui_font(22, "bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            header,
            text=subtitle,
            font=ui_font(13),
            text_color=COLORS["text_muted"],
        ).grid(row=1, column=0, sticky="w", pady=(4, 0))
        return card

    def _build_input_section(self, parent, row: int) -> None:
        card = self._create_card(parent, row, "Source Clip", "Choose a raw video, then GlidePrep will inspect its edges.")
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 20))
        inner.grid_columnconfigure(0, weight=1)

        self.input_preview_label = ctk.CTkLabel(
            inner,
            text="",
            width=PREVIEW_SIZE[0],
            height=PREVIEW_SIZE[1],
            corner_radius=26,
            fg_color=COLORS["bg_tertiary"],
            compound="center",
        )
        self.input_preview_label.grid(row=0, column=0, sticky="ew")

        actions = ctk.CTkFrame(inner, fg_color="transparent")
        actions.grid(row=1, column=0, sticky="ew", pady=(16, 0))
        actions.grid_columnconfigure(2, weight=1)

        self.select_button = ctk.CTkButton(
            actions,
            text="Select Video",
            command=self._select_video,
            width=180,
            height=44,
            font=ui_font(15, "bold"),
            fg_color=COLORS["primary"],
            hover_color=COLORS["primary_hover"],
            text_color="#111111",
            corner_radius=16,
        )
        self.select_button.grid(row=0, column=0, sticky="w")

        self.source_play_button = ctk.CTkButton(
            actions,
            text="Play",
            command=self._toggle_source_preview_playback,
            width=110,
            height=44,
            font=ui_font(14, "bold"),
            fg_color=COLORS["bg_tertiary"],
            hover_color="#252525",
            text_color=COLORS["text_primary"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=16,
            state="disabled",
        )
        self.source_play_button.grid(row=0, column=1, sticky="w", padx=(12, 0))

        meta = ctk.CTkFrame(actions, fg_color="transparent")
        meta.grid(row=0, column=2, sticky="ew", padx=(16, 0))
        meta.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            meta,
            textvariable=self.input_path_var,
            font=ui_font(16, "bold"),
            text_color=COLORS["text_primary"],
            justify="left",
            wraplength=760,
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            meta,
            textvariable=self.input_folder_var,
            font=ui_font(13),
            text_color=COLORS["text_secondary"],
            justify="left",
            wraplength=760,
        ).grid(row=1, column=0, sticky="w", pady=(6, 0))

        ctk.CTkLabel(
            meta,
            textvariable=self.metadata_var,
            font=mono_font(12),
            text_color=COLORS["primary_soft"],
        ).grid(row=2, column=0, sticky="w", pady=(10, 0))

        ctk.CTkLabel(
            meta,
            text="Tip: drag a clip straight onto the preview area to load it.",
            font=ui_font(12),
            text_color=COLORS["text_muted"],
        ).grid(row=3, column=0, sticky="w", pady=(10, 0))

        self._register_drop_target(self.input_preview_label)

    def _build_analysis_section(self, parent, row: int) -> None:
        card = self._create_card(parent, row, "Auto Cleanup Analysis", "Detected trims become optional cleanup switches for the final export.")
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 20))
        inner.grid_columnconfigure(0, weight=1)
        inner.grid_columnconfigure(1, weight=0)

        ctk.CTkLabel(
            inner,
            textvariable=self.analysis_var,
            font=ui_font(14),
            text_color=COLORS["text_secondary"],
            justify="left",
            wraplength=760,
        ).grid(row=0, column=0, sticky="w")

        self.analyze_button = ctk.CTkButton(
            inner,
            text="Analyze Clip",
            command=self._start_analysis,
            width=160,
            height=42,
            font=ui_font(14, "bold"),
            fg_color=COLORS["bg_tertiary"],
            hover_color="#252525",
            text_color=COLORS["text_primary"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=16,
        )
        self.analyze_button.grid(row=0, column=1, sticky="e", padx=(18, 0))
        self.analyze_button.configure(state="disabled")

    def _build_settings_section(self, parent, row: int) -> None:
        card = self._create_card(parent, row, "Cleanup + Framing", "Pick which detected trims to apply, then choose how the cleaned clip should fit its target canvas.")
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 22))
        inner.grid_columnconfigure(0, weight=1)
        inner.grid_columnconfigure(1, weight=1)

        cleanup_panel = ctk.CTkFrame(
            inner,
            fg_color=COLORS["bg_tertiary"],
            corner_radius=20,
            border_width=1,
            border_color=COLORS["border"],
        )
        cleanup_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        cleanup_panel.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            cleanup_panel,
            text="Cleanup",
            font=ui_font(18, "bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, sticky="w", padx=18, pady=(16, 6))

        for index, (label, variable) in enumerate(
            [
                ("Trim black head", self.use_black_head_var),
                ("Trim black tail", self.use_black_tail_var),
                ("Trim frozen head", self.use_freeze_head_var),
                ("Trim frozen tail", self.use_freeze_tail_var),
            ],
            start=1,
        ):
            ctk.CTkSwitch(
                cleanup_panel,
                text=label,
                variable=variable,
                font=ui_font(14),
                text_color=COLORS["text_secondary"],
                progress_color=COLORS["primary"],
                button_color=COLORS["primary_soft"],
                button_hover_color=COLORS["primary_hover"],
            ).grid(row=index, column=0, sticky="w", padx=18, pady=6)

        extra_trim = ctk.CTkFrame(cleanup_panel, fg_color="transparent")
        extra_trim.grid(row=5, column=0, sticky="ew", padx=18, pady=(14, 16))
        extra_trim.grid_columnconfigure((0, 1), weight=1)

        ctk.CTkLabel(
            extra_trim,
            text="Extra Trim In (s)",
            font=mono_font(12, "bold"),
            text_color=COLORS["text_muted"],
        ).grid(row=0, column=0, sticky="w", padx=(0, 8))
        ctk.CTkLabel(
            extra_trim,
            text="Extra Trim Out (s)",
            font=mono_font(12, "bold"),
            text_color=COLORS["text_muted"],
        ).grid(row=0, column=1, sticky="w", padx=(8, 0))

        self.trim_start_entry = ctk.CTkEntry(
            extra_trim,
            textvariable=self.trim_start_var,
            height=38,
            fg_color=COLORS["bg_secondary"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ui_font(14),
        )
        self.trim_start_entry.grid(row=1, column=0, sticky="ew", padx=(0, 8), pady=(6, 0))

        self.trim_end_entry = ctk.CTkEntry(
            extra_trim,
            textvariable=self.trim_end_var,
            height=38,
            fg_color=COLORS["bg_secondary"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ui_font(14),
        )
        self.trim_end_entry.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(6, 0))

        frame_panel = ctk.CTkFrame(
            inner,
            fg_color=COLORS["bg_tertiary"],
            corner_radius=20,
            border_width=1,
            border_color=COLORS["border"],
        )
        frame_panel.grid(row=0, column=1, sticky="nsew", padx=(10, 0))
        frame_panel.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            frame_panel,
            text="Framing",
            font=ui_font(18, "bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, sticky="w", padx=18, pady=(16, 6))

        self._build_labeled_combo(frame_panel, 1, "Target Canvas", self.aspect_var, list(ASPECT_PRESETS.keys()))
        self._build_labeled_combo(frame_panel, 2, "Frame Mode", self.frame_mode_var, FRAME_MODES)
        scale_header = ctk.CTkFrame(frame_panel, fg_color="transparent")
        scale_header.grid(row=5, column=0, sticky="ew", padx=18, pady=(14, 4))
        scale_header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            scale_header,
            text="Source Scale",
            font=mono_font(12, "bold"),
            text_color=COLORS["text_muted"],
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            scale_header,
            textvariable=self.frame_scale_var,
            font=mono_font(12, "bold"),
            text_color=COLORS["primary_soft"],
        ).grid(row=0, column=1, sticky="e")

        self.frame_scale_slider = ctk.CTkSlider(
            frame_panel,
            from_=FRAME_SCALE_MIN,
            to=FRAME_SCALE_MAX,
            number_of_steps=40,
            command=self._on_frame_scale_change,
            progress_color=COLORS["primary"],
            button_color=COLORS["primary_soft"],
            button_hover_color=COLORS["primary_hover"],
            fg_color=COLORS["track"],
        )
        self.frame_scale_slider.grid(row=6, column=0, sticky="ew", padx=18)
        self.frame_scale_slider.set(self.frame_scale)

        ctk.CTkLabel(
            frame_panel,
            text="Set the canvas here, then adjust the source directly in the framing preview.",
            font=ui_font(13),
            text_color=COLORS["text_secondary"],
            wraplength=420,
            justify="left",
        ).grid(row=7, column=0, sticky="w", padx=18, pady=(14, 10))

        rotation_header = ctk.CTkFrame(frame_panel, fg_color="transparent")
        rotation_header.grid(row=8, column=0, sticky="ew", padx=18, pady=(6, 4))
        rotation_header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            rotation_header,
            text="Rotation",
            font=mono_font(12, "bold"),
            text_color=COLORS["text_muted"],
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            rotation_header,
            textvariable=self.frame_rotation_var,
            font=mono_font(12, "bold"),
            text_color=COLORS["primary_soft"],
        ).grid(row=0, column=1, sticky="e")

        self.frame_rotation_slider = ctk.CTkSlider(
            frame_panel,
            from_=FRAME_ROTATION_MIN,
            to=FRAME_ROTATION_MAX,
            number_of_steps=50,
            command=self._on_frame_rotation_change,
            progress_color=COLORS["primary"],
            button_color=COLORS["primary_soft"],
            button_hover_color=COLORS["primary_hover"],
            fg_color=COLORS["track"],
        )
        self.frame_rotation_slider.grid(row=9, column=0, sticky="ew", padx=18)
        self.frame_rotation_slider.set(self.frame_rotation)

        preview_panel = ctk.CTkFrame(
            inner,
            fg_color=COLORS["bg_tertiary"],
            corner_radius=20,
            border_width=1,
            border_color=COLORS["border"],
        )
        preview_panel.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(18, 0))
        preview_panel.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            preview_panel,
            text="Framing Review",
            font=ui_font(18, "bold"),
            text_color=COLORS["text_primary"],
        ).grid(row=0, column=0, sticky="w", padx=18, pady=(16, 6))

        self.frame_preview_label = ctk.CTkLabel(
            preview_panel,
            text="",
            width=PREVIEW_SIZE[0],
            height=PREVIEW_SIZE[1],
            corner_radius=26,
            fg_color=COLORS["bg_secondary"],
        )
        self.frame_preview_label.grid(row=1, column=0, sticky="ew", padx=18)
        self.frame_preview_label.bind("<Button-1>", self._on_frame_preview_press)
        self.frame_preview_label.bind("<B1-Motion>", self._on_frame_preview_drag)
        self.frame_preview_label.bind("<ButtonRelease-1>", self._on_frame_preview_release)
        self.frame_preview_label.bind("<MouseWheel>", self._on_frame_preview_wheel)

        framing_footer = ctk.CTkFrame(preview_panel, fg_color="transparent")
        framing_footer.grid(row=2, column=0, sticky="ew", padx=18, pady=(14, 18))
        framing_footer.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            framing_footer,
            textvariable=self.frame_preview_meta_var,
            font=ui_font(13),
            text_color=COLORS["text_secondary"],
            wraplength=760,
            justify="left",
        ).grid(row=0, column=0, sticky="w")

        self.reset_framing_button = ctk.CTkButton(
            framing_footer,
            text="Reset Framing",
            command=self._reset_framing_anchor,
            width=148,
            height=40,
            font=ui_font(13, "bold"),
            fg_color=COLORS["bg_secondary"],
            hover_color="#252525",
            text_color=COLORS["text_primary"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=16,
        )
        self.reset_framing_button.grid(row=0, column=1, sticky="e", padx=(14, 0))

    def _build_labeled_combo(self, parent, row: int, label: str, variable, values: list[str]) -> None:
        ctk.CTkLabel(
            parent,
            text=label,
            font=mono_font(12, "bold"),
            text_color=COLORS["text_muted"],
        ).grid(row=row * 2 - 1, column=0, sticky="w", padx=18, pady=(12, 4))
        ctk.CTkComboBox(
            parent,
            variable=variable,
            values=values,
            height=40,
            fg_color=COLORS["bg_secondary"],
            border_color=COLORS["border"],
            button_color=COLORS["primary"],
            button_hover_color=COLORS["primary_hover"],
            dropdown_fg_color=COLORS["bg_tertiary"],
            dropdown_hover_color="#252525",
            dropdown_text_color=COLORS["text_primary"],
            font=ui_font(14),
            text_color=COLORS["text_primary"],
            state="readonly",
        ).grid(row=row * 2, column=0, sticky="ew", padx=18)

    def _build_output_section(self, parent, row: int) -> None:
        card = self._create_card(parent, row, "Output", "Set a preferred save path now, or render first and save after reviewing the preview.")
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 20))
        inner.grid_columnconfigure(1, weight=1)

        self.output_button = ctk.CTkButton(
            inner,
            text="Select Save Destination",
            command=self._select_output,
            width=220,
            height=44,
            font=ui_font(15, "bold"),
            fg_color=COLORS["bg_tertiary"],
            hover_color="#252525",
            text_color=COLORS["text_primary"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=16,
        )
        self.output_button.grid(row=0, column=0, sticky="w", padx=(0, 16))

        ctk.CTkLabel(
            inner,
            textvariable=self.output_path_var,
            font=ui_font(13),
            text_color=COLORS["text_secondary"],
            justify="left",
            wraplength=720,
        ).grid(row=0, column=1, sticky="w")

    def _build_result_section(self, parent, row: int) -> None:
        self.result_card = self._create_card(parent, row, "Preview Result", "Review the processed video here, then save it or adjust and run it again.")
        inner = ctk.CTkFrame(self.result_card, fg_color="transparent")
        inner.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 22))
        inner.grid_columnconfigure(0, weight=1)

        self.result_preview_label = ctk.CTkLabel(
            inner,
            text="",
            width=RESULT_PREVIEW_SIZE[0],
            height=RESULT_PREVIEW_SIZE[1],
            corner_radius=26,
            fg_color=COLORS["bg_tertiary"],
        )
        self.result_preview_label.grid(row=0, column=0, sticky="ew")

        ctk.CTkLabel(
            inner,
            textvariable=self.result_meta_var,
            font=ui_font(13),
            text_color=COLORS["text_secondary"],
            wraplength=780,
            justify="left",
        ).grid(row=1, column=0, sticky="w", pady=(14, 0))

        actions = ctk.CTkFrame(inner, fg_color="transparent")
        actions.grid(row=2, column=0, sticky="ew", pady=(18, 0))

        self.result_play_button = ctk.CTkButton(
            actions,
            text="Play",
            command=self._toggle_result_preview_playback,
            width=110,
            height=42,
            font=ui_font(14, "bold"),
            fg_color=COLORS["bg_tertiary"],
            hover_color="#252525",
            text_color=COLORS["text_primary"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=16,
            state="disabled",
        )
        self.result_play_button.grid(row=0, column=0, sticky="w")

        self.save_result_button = ctk.CTkButton(
            actions,
            text="Save Export",
            command=self._save_result,
            width=148,
            height=42,
            font=ui_font(14, "bold"),
            fg_color=COLORS["primary"],
            hover_color=COLORS["primary_hover"],
            text_color="#111111",
            corner_radius=16,
            state="disabled",
        )
        self.save_result_button.grid(row=0, column=1, sticky="w", padx=(12, 0))

        self.redo_result_button = ctk.CTkButton(
            actions,
            text="Redo",
            command=self._redo_result,
            width=110,
            height=42,
            font=ui_font(14, "bold"),
            fg_color=COLORS["bg_tertiary"],
            hover_color="#252525",
            text_color=COLORS["text_primary"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=16,
            state="disabled",
        )
        self.redo_result_button.grid(row=0, column=2, sticky="w", padx=(12, 0))

        self.discard_result_button = ctk.CTkButton(
            actions,
            text="Discard",
            command=self._discard_result,
            width=118,
            height=42,
            font=ui_font(14, "bold"),
            fg_color=COLORS["bg_tertiary"],
            hover_color="#252525",
            text_color=COLORS["text_primary"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=16,
            state="disabled",
        )
        self.discard_result_button.grid(row=0, column=3, sticky="w", padx=(12, 0))

    def _build_action_section(self, parent, row: int) -> None:
        card = self._create_card(parent, row, "Prepare", "When the framing looks right, prep the video and review the result below.")
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 22))
        inner.grid_columnconfigure(0, weight=1)

        action_row = ctk.CTkFrame(inner, fg_color="transparent")
        action_row.grid(row=0, column=0, sticky="ew")
        action_row.grid_columnconfigure(0, weight=1)

        self.generate_button = ctk.CTkButton(
            action_row,
            text="Prep The Video",
            command=self._start_export,
            width=240,
            height=50,
            font=ui_font(16, "bold"),
            fg_color=COLORS["primary"],
            hover_color=COLORS["primary_hover"],
            text_color="#111111",
            corner_radius=18,
        )
        self.generate_button.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            action_row,
            textvariable=self.status_var,
            font=mono_font(12, "bold"),
            text_color=COLORS["primary_soft"],
        ).grid(row=0, column=1, sticky="e")

        self.progress_bar = ctk.CTkProgressBar(
            inner,
            height=14,
            fg_color=COLORS["track"],
            progress_color=COLORS["primary"],
            corner_radius=999,
        )
        self.progress_bar.grid(row=1, column=0, sticky="ew", pady=(16, 14))
        self.progress_bar.set(0)

        self.log_box = ctk.CTkTextbox(
            inner,
            height=250,
            fg_color=COLORS["bg_tertiary"],
            border_width=1,
            border_color=COLORS["border"],
            text_color=COLORS["text_secondary"],
            font=mono_font(12),
            corner_radius=18,
            wrap="word",
        )
        self.log_box.grid(row=2, column=0, sticky="nsew")
        self.log_box.insert("1.0", "GlidePrep ready.\n")
        self.log_box.configure(state="disabled")

    def _register_drop_target(self, widget) -> None:
        widget.drop_target_register(DND_FILES)
        widget.dnd_bind("<<Drop>>", self._on_drop)

    def _parse_drop_data(self, raw_data: str) -> Optional[Path]:
        try:
            entries = self.tk.splitlist(raw_data)
        except Exception:
            entries = [raw_data]
        for entry in entries:
            candidate = Path(str(entry).strip("{}")).expanduser()
            if candidate.exists():
                return candidate
        return None

    def _on_drop(self, event):
        path = self._parse_drop_data(event.data)
        if path is None:
            self.log("Drop ignored: no valid file path was found.")
            return COPY
        self._load_video(path)
        return COPY

    def _set_input_placeholder(self) -> None:
        self._stop_source_preview_playback()
        image = build_preview_image(
            None,
            "Drop Video",
            "Choose a source clip to begin.",
            footer="",
        )
        self.input_preview_image = ctk.CTkImage(light_image=image, dark_image=image, size=PREVIEW_SIZE)
        self.input_preview_label.configure(image=self.input_preview_image, text="")
        if hasattr(self, "source_play_button"):
            self.source_play_button.configure(state="disabled", text="Play")

    def _set_frame_preview_placeholder(self) -> None:
        image, interaction = build_framing_preview_image(
            None,
            (1920, 1080),
            self.aspect_var.get(),
            self.frame_mode_var.get(),
            self.anchor_x,
            self.anchor_y,
            self.frame_scale,
            self.frame_rotation,
        )
        self.frame_preview_state = interaction
        self.frame_preview_image = ctk.CTkImage(light_image=image, dark_image=image, size=PREVIEW_SIZE)
        self.frame_preview_label.configure(image=self.frame_preview_image, text="")
        self.frame_preview_meta_var.set("Drag to move. Drag a corner to scale. Rotation is above.")

    def _set_result_placeholder(self) -> None:
        self._stop_result_preview_playback()
        image = build_preview_image(
            None,
            "Preview Result",
            "Prep the video to review it here.",
            footer="",
        )
        self.result_preview_image = ctk.CTkImage(light_image=image, dark_image=image, size=RESULT_PREVIEW_SIZE)
        self.result_preview_label.configure(image=self.result_preview_image, text="")
        self.result_meta_var.set("No preview yet.")
        self.save_result_button.configure(state="disabled")
        self.redo_result_button.configure(state="disabled")
        self.discard_result_button.configure(state="disabled")
        if hasattr(self, "result_play_button"):
            self.result_play_button.configure(state="disabled", text="Play")

    def _update_source_preview_frame(self, frame: Optional[Image.Image], timestamp: float) -> None:
        image = build_preview_image(
            frame,
            "Source Preview",
            f"{format_seconds(timestamp)} / {format_seconds(self.source_preview_duration)}" if self.source_preview_duration > 0 else format_seconds(timestamp),
            footer="",
        )
        self.input_preview_image = ctk.CTkImage(light_image=image, dark_image=image, size=PREVIEW_SIZE)
        self.input_preview_label.configure(image=self.input_preview_image, text="")

    def _source_preview_tick(self) -> None:
        self.source_preview_job = None
        if not self.source_preview_playing or self.video_path is None or self.source_preview_duration <= 0:
            return
        fps = 12.0
        if self.video_info is not None and self.video_info.frame_rate:
            fps = clamp(self.video_info.frame_rate, 8.0, 24.0)
        frame = extract_frame(self.video_path, self.source_preview_time)
        self._update_source_preview_frame(frame, self.source_preview_time)
        self.source_preview_time += 1.0 / fps
        if self.source_preview_time >= self.source_preview_duration:
            self.source_preview_time = 0.0
        self.source_preview_job = self.after(int(1000 / fps), self._source_preview_tick)

    def _stop_source_preview_playback(self) -> None:
        self.source_preview_playing = False
        if self.source_preview_job is not None:
            self.after_cancel(self.source_preview_job)
            self.source_preview_job = None
        if hasattr(self, "source_play_button"):
            self.source_play_button.configure(text="Play")

    def _toggle_source_preview_playback(self) -> None:
        if self.video_path is None:
            return
        if self.source_preview_playing:
            self._stop_source_preview_playback()
            return
        self.source_preview_playing = True
        self.source_play_button.configure(text="Pause")
        self._source_preview_tick()

    def _update_result_preview_frame(self, frame: Optional[Image.Image], timestamp: float) -> None:
        image = build_preview_image(
            frame,
            "Preview Result",
            f"{format_seconds(timestamp)} / {format_seconds(self.result_preview_duration)}" if self.result_preview_duration > 0 else format_seconds(timestamp),
            footer="",
        )
        self.result_preview_image = ctk.CTkImage(light_image=image, dark_image=image, size=RESULT_PREVIEW_SIZE)
        self.result_preview_label.configure(image=self.result_preview_image, text="")

    def _result_preview_tick(self) -> None:
        self.result_preview_job = None
        if not self.result_preview_playing or self.pending_result_path is None or self.result_preview_duration <= 0:
            return
        fps = 12.0
        frame = extract_frame(self.pending_result_path, self.result_preview_time)
        self._update_result_preview_frame(frame, self.result_preview_time)
        self.result_preview_time += 1.0 / fps
        if self.result_preview_time >= self.result_preview_duration:
            self.result_preview_time = 0.0
        self.result_preview_job = self.after(int(1000 / fps), self._result_preview_tick)

    def _stop_result_preview_playback(self) -> None:
        self.result_preview_playing = False
        if self.result_preview_job is not None:
            self.after_cancel(self.result_preview_job)
            self.result_preview_job = None
        if hasattr(self, "result_play_button"):
            self.result_play_button.configure(text="Play")

    def _toggle_result_preview_playback(self) -> None:
        if self.pending_result_path is None or not self.pending_result_path.exists():
            return
        if self.result_preview_playing:
            self._stop_result_preview_playback()
            return
        self.result_preview_playing = True
        self.result_play_button.configure(text="Pause")
        self._result_preview_tick()

    def _update_input_preview(self) -> None:
        if self.video_path is None or self.video_info is None:
            self._set_input_placeholder()
            return
        preview_time = self.video_info.duration * 0.25
        frame = self.source_preview_frame or extract_frame(self.video_path, preview_time)
        self.source_preview_duration = self.video_info.duration
        self.source_preview_time = preview_time
        self._update_source_preview_frame(frame, preview_time)
        if hasattr(self, "source_play_button"):
            self.source_play_button.configure(state="normal", text="Play")

    def _sync_frame_scale_ui(self) -> None:
        effective_scale = effective_frame_scale(self.frame_mode_var.get(), self.frame_scale)
        if abs(effective_scale - self.frame_scale) > 0.0001:
            self.frame_scale = effective_scale
        self.frame_scale_var.set(f"{int(round(self.frame_scale * 100))}%")
        if hasattr(self, "frame_scale_slider") and abs(self.frame_scale_slider.get() - self.frame_scale) > 0.0001:
            self.frame_scale_slider.set(self.frame_scale)

    def _sync_frame_rotation_ui(self) -> None:
        self.frame_rotation = clamp(self.frame_rotation, FRAME_ROTATION_MIN, FRAME_ROTATION_MAX)
        self.frame_rotation_var.set(f"{int(round(self.frame_rotation))}°")
        if hasattr(self, "frame_rotation_slider") and abs(self.frame_rotation_slider.get() - self.frame_rotation) > 0.0001:
            self.frame_rotation_slider.set(self.frame_rotation)

    def _handle_framing_settings_change(self) -> None:
        self._sync_frame_scale_ui()
        self._sync_frame_rotation_ui()
        self._update_frame_preview()

    def _on_frame_scale_change(self, value: float) -> None:
        self.frame_scale = float(value)
        self._sync_frame_scale_ui()
        self._update_frame_preview()

    def _on_frame_rotation_change(self, value: float) -> None:
        self.frame_rotation = float(value)
        self._sync_frame_rotation_ui()
        self._update_frame_preview()

    def _update_frame_preview(self) -> None:
        if self.video_info is None or self.source_preview_frame is None:
            self._set_frame_preview_placeholder()
            return

        image, interaction = build_framing_preview_image(
            self.source_preview_frame,
            (self.video_info.width, self.video_info.height),
            self.aspect_var.get(),
            self.frame_mode_var.get(),
            self.anchor_x,
            self.anchor_y,
            self.frame_scale,
            self.frame_rotation,
        )
        self.frame_preview_state = interaction
        self.frame_preview_image = ctk.CTkImage(light_image=image, dark_image=image, size=PREVIEW_SIZE)
        self.frame_preview_label.configure(image=self.frame_preview_image, text="")

        if ASPECT_PRESETS[self.aspect_var.get()] is None:
            self.frame_preview_meta_var.set("Original keeps the full frame.")
            return

        self.frame_preview_meta_var.set(
            f"{self.aspect_var.get()} | {self.frame_mode_var.get()} | {int(round(self.frame_scale * 100))}% | {int(round(self.frame_rotation))}°"
        )

    def _update_anchor_from_source_origin(self, source_left: float, source_top: float) -> None:
        if self.frame_preview_state is None:
            return

        left, top, right, bottom = self.frame_preview_state.canvas_box
        source_box = self.frame_preview_state.source_box
        source_w = source_box[2] - source_box[0]
        source_h = source_box[3] - source_box[1]
        free_w = (right - left) - source_w
        free_h = (bottom - top) - source_h

        if abs(free_w) <= 1:
            self.anchor_x = 0.5
        else:
            self.anchor_x = clamp((source_left - left) / free_w, 0.0, 1.0)

        if abs(free_h) <= 1:
            self.anchor_y = 0.5
        else:
            self.anchor_y = clamp((source_top - top) / free_h, 0.0, 1.0)

        self._update_frame_preview()

    def _set_scale_from_pointer(self, x: float, y: float) -> None:
        center_x, center_y = self.frame_drag_center
        current_distance = max(12.0, ((x - center_x) ** 2 + (y - center_y) ** 2) ** 0.5)
        ratio = current_distance / max(12.0, self.frame_drag_start_distance)
        new_scale = clamp(self.frame_drag_start_scale * ratio, FRAME_SCALE_MIN, FRAME_SCALE_MAX)
        new_scale = effective_frame_scale(self.frame_mode_var.get(), new_scale)
        scale_ratio = new_scale / max(0.001, self.frame_drag_start_scale)
        source_w, source_h = self.frame_drag_source_size
        desired_left = center_x - (source_w * scale_ratio) / 2.0
        desired_top = center_y - (source_h * scale_ratio) / 2.0
        self.frame_scale = new_scale
        self._sync_frame_scale_ui()
        self._update_anchor_from_source_origin(desired_left, desired_top)

    def _on_frame_preview_press(self, event) -> None:
        if self.frame_preview_state is None:
            return
        left, top, right, bottom = self.frame_preview_state.canvas_box
        if not (left <= event.x <= right and top <= event.y <= bottom):
            return
        self.frame_drag_active = True
        source_left, source_top, source_right, source_bottom = self.frame_preview_state.source_box
        visible_left, visible_top, visible_right, visible_bottom = self.frame_preview_state.visible_box
        handle_radius = 22
        near_corner = any(
            abs(event.x - handle_x) <= handle_radius and abs(event.y - handle_y) <= handle_radius
            for handle_x, handle_y in [
                (visible_left, visible_top),
                (visible_right, visible_top),
                (visible_left, visible_bottom),
                (visible_right, visible_bottom),
            ]
        )
        if near_corner:
            self.frame_drag_mode = "scale"
            self.frame_drag_center = ((source_left + source_right) / 2.0, (source_top + source_bottom) / 2.0)
            self.frame_drag_start_scale = self.frame_scale
            self.frame_drag_source_size = (source_right - source_left, source_bottom - source_top)
            self.frame_drag_start_distance = max(
                12.0,
                ((event.x - self.frame_drag_center[0]) ** 2 + (event.y - self.frame_drag_center[1]) ** 2) ** 0.5,
            )
            return
        self.frame_drag_mode = "move"
        self.frame_drag_offset = (event.x - source_left, event.y - source_top)

    def _on_frame_preview_drag(self, event) -> None:
        if not self.frame_drag_active:
            return
        if self.frame_drag_mode == "scale":
            self._set_scale_from_pointer(event.x, event.y)
            return
        offset_x, offset_y = self.frame_drag_offset
        self._update_anchor_from_source_origin(event.x - offset_x, event.y - offset_y)

    def _on_frame_preview_release(self, _event) -> None:
        self.frame_drag_active = False
        self.frame_drag_mode = "move"

    def _on_frame_preview_wheel(self, event) -> None:
        step = 0.05 if event.delta > 0 else -0.05
        self.frame_scale = clamp(self.frame_scale + step, FRAME_SCALE_MIN, FRAME_SCALE_MAX)
        self._sync_frame_scale_ui()
        self._update_frame_preview()

    def _reset_framing_anchor(self) -> None:
        self.anchor_x = 0.5
        self.anchor_y = 0.5
        self.frame_scale = FRAME_SCALE_DEFAULT
        self.frame_rotation = FRAME_ROTATION_DEFAULT
        self._sync_frame_scale_ui()
        self._sync_frame_rotation_ui()
        self._update_frame_preview()

    def _load_video(self, path: Path) -> None:
        self._stop_source_preview_playback()
        self._discard_result()
        self.video_path = path
        self.input_path_var.set("Loading source clip...")
        self.input_folder_var.set("Preparing preview and analysis.")
        self.anchor_x = 0.5
        self.anchor_y = 0.5
        self.frame_scale = FRAME_SCALE_DEFAULT
        self.frame_rotation = FRAME_ROTATION_DEFAULT
        self._sync_frame_scale_ui()
        self._sync_frame_rotation_ui()
        self.log(f"Selected input: {self.video_path}")

        self.output_path = self.video_path.with_name(f"{self.video_path.stem}_glideprep.mp4")
        self.output_path_var.set(compact_path_text(self.output_path))

        try:
            self.video_info = probe_video(self.video_path, self._get_ffprobe_path())
            preview_time = self.video_info.duration * 0.25
            self.source_preview_frame = extract_frame(self.video_path, preview_time)
            orientation = describe_orientation(self.video_info.width, self.video_info.height)
            self.input_path_var.set(f"{orientation} source clip loaded")
            self.input_folder_var.set("Ready for cleanup and framing.")
            self.metadata_var.set(
                f"Duration {format_seconds(self.video_info.duration)} | "
                f"{self.video_info.width}x{self.video_info.height} | "
                f"Audio {'Yes' if self.video_info.has_audio else 'No'}"
            )
            self._update_input_preview()
            self._update_frame_preview()
        except Exception:
            self.source_preview_frame = None
            self.metadata_var.set("Duration -- | Resolution -- | Audio --")
            self._set_input_placeholder()
            self._set_frame_preview_placeholder()

        self._start_analysis()

    def _select_video(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select Source Video",
            filetypes=[
                ("Video Files", "*.mp4;*.mov;*.mkv;*.avi;*.webm;*.m4v"),
                ("All Files", "*.*"),
            ],
        )
        if not chosen:
            return
        self._load_video(Path(chosen))

    def _select_output(self) -> None:
        suggested_name = "glideprep_output.mp4"
        if self.video_path is not None:
            suggested_name = f"{self.video_path.stem}_glideprep.mp4"

        chosen = filedialog.asksaveasfilename(
            title="Select Save Destination",
            defaultextension=".mp4",
            initialfile=suggested_name,
            filetypes=[("MP4 Video", "*.mp4")],
        )
        if not chosen:
            return

        self.output_path = Path(chosen)
        self.output_path_var.set(compact_path_text(self.output_path))
        self.log(f"Output destination set: {self.output_path}")

    def _get_ffmpeg_path(self) -> str:
        if self.ffmpeg_path is None:
            self.ffmpeg_path = resolve_binary("ffmpeg")
        return self.ffmpeg_path

    def _get_ffprobe_path(self) -> str:
        if self.ffprobe_path is None:
            self.ffprobe_path = resolve_binary("ffprobe")
        return self.ffprobe_path

    def _set_busy(self, mode: str) -> None:
        self.mode = mode
        busy = mode != "idle"
        state = "disabled" if busy else "normal"
        self.select_button.configure(state=state)
        self.output_button.configure(state=state)
        self.generate_button.configure(state=state)
        self.analyze_button.configure(state=state if self.video_path is not None else "disabled")
        self.reset_framing_button.configure(state=state)
        self.frame_scale_slider.configure(state=state)
        self.frame_rotation_slider.configure(state=state)
        self.source_play_button.configure(state=state if self.video_path is not None else "disabled")
        self.result_play_button.configure(state="disabled" if busy else ("normal" if self.pending_result_path is not None and self.pending_result_path.exists() else "disabled"))
        if busy:
            self._stop_source_preview_playback()
            self._stop_result_preview_playback()
            self.save_result_button.configure(state="disabled")
            self.redo_result_button.configure(state="disabled")
            self.discard_result_button.configure(state="disabled")
        if not busy:
            self.analyze_button.configure(state="normal" if self.video_path is not None else "disabled")
            self.generate_button.configure(state="normal")
            self.source_play_button.configure(state="normal" if self.video_path is not None else "disabled")
            if self.pending_result_path is not None and self.pending_result_path.exists():
                self.result_play_button.configure(state="normal")
                self.save_result_button.configure(state="normal")
                self.redo_result_button.configure(state="normal")
                self.discard_result_button.configure(state="normal")

    def _start_analysis(self) -> None:
        if self.mode != "idle":
            return
        if self.video_path is None:
            messagebox.showwarning(APP_NAME, "Select a source video first.")
            return

        try:
            ffmpeg_path = self._get_ffmpeg_path()
            ffprobe_path = self._get_ffprobe_path()
        except FileNotFoundError as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return

        self.clear_log()
        self.progress_bar.set(0)
        self._set_status("Analyzing clip")
        self._set_busy("analysis")
        self.log(f"Using ffmpeg: {ffmpeg_path}")
        self.log(f"Using ffprobe: {ffprobe_path}")
        self.log("Scanning clip edges for black frames and frozen sections.")
        self.worker_thread = threading.Thread(target=self._run_analysis, daemon=True)
        self.worker_thread.start()

    def _run_analysis(self) -> None:
        try:
            assert self.video_path is not None
            self._set_progress(0.05)
            info, summary = analyze_video(self.video_path, self._get_ffmpeg_path(), self._get_ffprobe_path())
            self.video_info = info
            self.detection_summary = summary
            self._set_progress(1.0)
            self.log(
                f"Detected clip metadata: {format_seconds(info.duration)} | "
                f"{info.width}x{info.height} | Audio {'yes' if info.has_audio else 'no'}"
            )
            self.log(f"Edge analysis: {summary.describe()}")
            self.after(0, self._apply_analysis_results)
        except Exception as exc:
            self.log(f"ERROR: {exc}")
            self._notify_error("Analysis failed.", str(exc))
        finally:
            self.after(0, self._finish_busy)

    def _apply_analysis_results(self) -> None:
        assert self.video_info is not None
        self.metadata_var.set(
            f"Duration {format_seconds(self.video_info.duration)} | "
            f"Resolution {self.video_info.width}x{self.video_info.height} | "
            f"Audio {'Yes' if self.video_info.has_audio else 'No'}"
        )
        self.analysis_var.set(self.detection_summary.describe())
        self.use_black_head_var.set(self.detection_summary.black_head_trim > 0)
        self.use_black_tail_var.set(self.detection_summary.black_tail_trim > 0)
        self.use_freeze_head_var.set(self.detection_summary.freeze_head_trim > 0)
        self.use_freeze_tail_var.set(self.detection_summary.freeze_tail_trim > 0)
        self._set_status("Analysis ready")

    def _effective_trims(self) -> tuple[float, float]:
        auto_start = 0.0
        auto_end = 0.0
        if self.use_black_head_var.get():
            auto_start = max(auto_start, self.detection_summary.black_head_trim)
        if self.use_freeze_head_var.get():
            auto_start = max(auto_start, self.detection_summary.freeze_head_trim)
        if self.use_black_tail_var.get():
            auto_end = max(auto_end, self.detection_summary.black_tail_trim)
        if self.use_freeze_tail_var.get():
            auto_end = max(auto_end, self.detection_summary.freeze_tail_trim)

        extra_start = safe_float(self.trim_start_var.get(), "Extra Trim In")
        extra_end = safe_float(self.trim_end_var.get(), "Extra Trim Out")
        return auto_start + extra_start, auto_end + extra_end

    def _start_export(self) -> None:
        if self.mode != "idle":
            return
        if self.video_path is None:
            messagebox.showwarning(APP_NAME, "Select a source video first.")
            return

        try:
            ffmpeg_path = self._get_ffmpeg_path()
            ffprobe_path = self._get_ffprobe_path()
            if self.video_info is None:
                self.video_info, self.detection_summary = analyze_video(self.video_path, ffmpeg_path, ffprobe_path)
                self.after(0, self._apply_analysis_results)
            trim_start, trim_end = self._effective_trims()
            assert self.video_info is not None
            if trim_start + trim_end >= self.video_info.duration - 0.25:
                raise ValueError("The trim settings remove the entire clip.")
        except Exception as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return

        self.clear_log()
        self.progress_bar.set(0)
        self._set_status("Preparing video")
        self._set_busy("render")
        self.log("Starting GlidePrep export.")
        self.log(f"Using ffmpeg: {ffmpeg_path}")
        self.log(f"Using ffprobe: {ffprobe_path}")
        self.log(f"Applied trim in: {trim_start:.2f}s")
        self.log(f"Applied trim out: {trim_end:.2f}s")
        self.log(f"Canvas preset: {self.aspect_var.get()}")
        self.log(
            f"Frame mode: {self.frame_mode_var.get()} | "
            f"Scale: {self.frame_scale:.3f} | Rotation: {self.frame_rotation:.2f}° | "
            f"Anchor X: {self.anchor_x:.3f} | Anchor Y: {self.anchor_y:.3f}"
        )
        self.worker_thread = threading.Thread(target=self._run_export, daemon=True)
        self.worker_thread.start()

    def _run_export(self) -> None:
        temp_dir: Optional[Path] = None
        try:
            assert self.video_path is not None
            assert self.video_info is not None
            trim_start, trim_end = self._effective_trims()
            temp_dir = Path(tempfile.mkdtemp(prefix="glideprep_"))
            preview_path = temp_dir / "glideprep-preview.mp4"
            config = RenderConfig(
                input_path=self.video_path,
                output_path=preview_path,
                trim_start=trim_start,
                trim_end=trim_end,
                aspect_preset=self.aspect_var.get(),
                frame_mode=self.frame_mode_var.get(),
                anchor_x=self.anchor_x,
                anchor_y=self.anchor_y,
                frame_scale=self.frame_scale,
                frame_rotation=self.frame_rotation,
                has_audio=self.video_info.has_audio,
            )
            render_video(
                config,
                self.video_info.duration,
                self._get_ffmpeg_path(),
                log_callback=self.log,
                progress_callback=self._set_progress,
            )
            self._set_progress(1.0)
            self.after(0, lambda: self._apply_export_preview(preview_path, temp_dir))
        except Exception as exc:
            if temp_dir is not None and temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            self.log(f"ERROR: {exc}")
            self._notify_error("GlidePrep export failed.", str(exc))
        finally:
            self.after(0, self._finish_busy)

    def _apply_export_preview(self, preview_path: Path, temp_dir: Path) -> None:
        self._stop_result_preview_playback()
        self._cleanup_pending_result()
        self.pending_result_dir = temp_dir
        self.pending_result_path = preview_path
        self.saved_result_path = None

        preview_duration = self.video_info.duration if self.video_info is not None else 0.0
        try:
            info = probe_video(preview_path, self._get_ffprobe_path())
            preview_duration = info.duration
        except Exception:
            pass

        self.result_preview_duration = preview_duration
        self.result_preview_time = 0.0
        preview_frame = extract_frame(preview_path, max(0.0, preview_duration * 0.5))
        self._update_result_preview_frame(preview_frame, max(0.0, preview_duration * 0.5))
        self.result_meta_var.set("Preview ready. Play it, save it, or keep adjusting.")
        self.result_play_button.configure(state="normal", text="Play")
        self.save_result_button.configure(state="normal")
        self.redo_result_button.configure(state="normal")
        self.discard_result_button.configure(state="normal")
        self._set_status("Preview ready")
        self.log(f"Preview ready: {preview_path}")

    def _cleanup_pending_result(self) -> None:
        self._stop_result_preview_playback()
        if self.pending_result_dir is not None and self.pending_result_dir.exists():
            shutil.rmtree(self.pending_result_dir, ignore_errors=True)
        self.pending_result_dir = None
        self.pending_result_path = None
        self.saved_result_path = None
        self.result_preview_duration = 0.0
        self.result_preview_time = 0.0

    def _save_result(self) -> None:
        if self.pending_result_path is None or not self.pending_result_path.exists():
            messagebox.showwarning(APP_NAME, "Prep the video first.")
            return

        if self.output_path is None:
            self._select_output()
            if self.output_path is None:
                return

        assert self.output_path is not None
        if self.output_path.exists() and not messagebox.askyesno(APP_NAME, f"Overwrite existing file?\n\n{self.output_path}"):
            return

        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.pending_result_path, self.output_path)
        self.saved_result_path = self.output_path
        self.output_path_var.set(compact_path_text(self.output_path))
        self.result_meta_var.set("Export saved.")
        self.log(f"Saved export to: {self.output_path}")
        self._set_status("Export saved")

    def _redo_result(self) -> None:
        self._discard_result()
        self._start_export()

    def _discard_result(self) -> None:
        self._cleanup_pending_result()
        if hasattr(self, "result_preview_label"):
            self._set_result_placeholder()

    def log(self, message: str) -> None:
        self.after(0, self._append_log, message)

    def clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _append_log(self, message: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"{message}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _set_progress(self, value: float) -> None:
        self.after(0, self.progress_bar.set, clamp(value, 0.0, 1.0))

    def _set_status(self, message: str) -> None:
        self.after(0, self.status_var.set, message)

    def _notify_success(self, message: str) -> None:
        self.after(0, lambda: messagebox.showinfo(APP_NAME, message))

    def _notify_error(self, title: str, details: str) -> None:
        self.after(0, lambda: messagebox.showerror(APP_NAME, f"{title}\n\n{details}"))

    def _finish_busy(self) -> None:
        self._set_busy("idle")

    def _on_close(self) -> None:
        if self.mode != "idle":
            if not messagebox.askyesno(APP_NAME, "A task is still running. Close the app anyway?"):
                return
        self._stop_source_preview_playback()
        self._stop_result_preview_playback()
        self._cleanup_pending_result()
        self.destroy()


def main() -> None:
    app = GlidePrepApp()
    app.mainloop()


if __name__ == "__main__":
    main()
