"""Contact sheets and size ceilings for everything the pipeline hands to a model.

Two problems this solves, both of them cost problems:

*Coherence.* A model given one sheet holding every character, or every prop, renders them
consistently with each other. Twenty separate reference images cannot be passed at all —
providers cap reference counts in the low single digits (`MAX_REFERENCE_IMAGES`).

*Payload size.* Providers reject oversized images, and tokens are billed by pixel area, so
sources are scaled to a uniform width **before** tiling rather than pasted at native size —
twenty 4K frames tiled raw is a file nobody can upload.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import json
import logging
import math
from pathlib import Path
import shutil
import subprocess
import tempfile

from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.core.config import CJK_FONT_PATH
from app.services.artifact_service import CJK_FONT_CANDIDATES


logger = logging.getLogger(__name__)

# What a provider will accept in one reference image, and the ceiling the plan calls for.
MAX_SHEET_BYTES = 10 * 1024 * 1024
# 允许后端兜底自动压缩的原始图片体积上限，防止异常超大载荷耗尽内存。
MAX_COMPRESSIBLE_IMAGE_BYTES = 50 * 1024 * 1024
# Wide enough that a face on a tiled sheet is still legible, small enough that a 20-cell
# sheet stays a few megabytes.
DEFAULT_CELL_WIDTH = 1080
LABEL_HEIGHT = 56
LABEL_PADDING = 12
SHEET_BACKGROUND = (255, 255, 255)
LABEL_BACKGROUND = (244, 244, 245)
LABEL_COLOR = (24, 24, 27)
GRID_COLOR = (212, 212, 216)
# Below this, further JPEG quality cuts stop buying much and just destroy the reference.
MIN_JPEG_QUALITY = 45


@dataclass(frozen=True)
class SheetCell:
    """One tile: the image bytes and the name the model should associate with them."""

    data: bytes
    label: str = ""


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """A font that can draw Chinese labels, falling back to Pillow's built-in.

    The label is a convenience for the model, not the payload, so an environment without a
    CJK font renders boxes rather than failing the whole sheet.
    """
    for candidate in (CJK_FONT_PATH, *CJK_FONT_CANDIDATES):
        if candidate and Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    logger.info("no CJK font available for sheet labels; falling back to the bitmap font")
    return ImageFont.load_default()


def _open(data: bytes) -> Image.Image:
    image = Image.open(BytesIO(data))
    image.load()
    # Sheets are flattened to RGB, so alpha is composited over the sheet background here
    # rather than turning into black boxes at save time.
    if image.mode in {"RGBA", "LA", "P"}:
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, SHEET_BACKGROUND)
        canvas.paste(rgba, mask=rgba.split()[-1])
        return canvas
    return image.convert("RGB")


def _scaled(image: Image.Image, width: int) -> Image.Image:
    """Uniform width, aspect preserved. Never upscales: enlarging adds bytes, not detail."""
    if image.width <= width:
        return image
    height = max(1, round(image.height * width / image.width))
    return image.resize((width, height), Image.LANCZOS)


def grid_columns(count: int) -> int:
    """A roughly square grid, which keeps the sheet from becoming a long thin strip."""
    return max(1, math.ceil(math.sqrt(count))) if count else 1


def merge_images(
    cells: list[SheetCell],
    *,
    columns: int = 0,
    cell_width: int = DEFAULT_CELL_WIDTH,
    limit: int = MAX_SHEET_BYTES,
) -> bytes:
    """Tile images into one labelled contact sheet, scaled first and capped at `limit`.

    Cells that cannot be decoded are skipped rather than failing the sheet: one unreadable
    portrait should not cost the user every other reference in the batch.
    """
    loaded: list[tuple[Image.Image, str]] = []
    for index, cell in enumerate(cells):
        try:
            loaded.append((_scaled(_open(cell.data), cell_width), cell.label.strip()))
        except (OSError, ValueError):
            logger.info("skipping undecodable sheet cell index=%d label=%s", index, cell.label)
    if not loaded:
        raise ValueError("no readable images to merge")

    labelled = any(label for _, label in loaded)
    label_height = LABEL_HEIGHT if labelled else 0
    column_count = columns if columns > 0 else grid_columns(len(loaded))
    column_count = min(column_count, len(loaded))
    row_count = math.ceil(len(loaded) / column_count)
    # A uniform cell height keeps the grid aligned when sources differ in aspect ratio.
    cell_height = max(image.height for image, _ in loaded)

    sheet = Image.new(
        "RGB",
        (column_count * cell_width, row_count * (cell_height + label_height)),
        SHEET_BACKGROUND,
    )
    draw = ImageDraw.Draw(sheet)
    font = _load_font(28) if labelled else None

    for index, (image, label) in enumerate(loaded):
        column, row = index % column_count, index // column_count
        left = column * cell_width
        top = row * (cell_height + label_height)
        # Centred inside its cell, so a portrait next to a landscape still reads as a grid.
        sheet.paste(image, (left + (cell_width - image.width) // 2, top + (cell_height - image.height) // 2))
        draw.rectangle(
            [left, top, left + cell_width - 1, top + cell_height + label_height - 1],
            outline=GRID_COLOR,
            width=2,
        )
        if label_height and font is not None:
            band_top = top + cell_height
            draw.rectangle([left, band_top, left + cell_width - 1, band_top + label_height - 1], fill=LABEL_BACKGROUND)
            draw.text(
                (left + LABEL_PADDING, band_top + LABEL_PADDING),
                label[:40],
                fill=LABEL_COLOR,
                font=font,
            )

    return compress_under(_encode(sheet, quality=92), limit=limit, image=sheet)


def _encode(image: Image.Image, *, quality: int) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True, subsampling=1)
    return buffer.getvalue()


def compress_under(data: bytes, *, limit: int = MAX_SHEET_BYTES, image: Image.Image | None = None) -> bytes:
    """Shrink an image until it fits `limit`: quality first, then resolution.

    Quality goes first because it costs the least detail per byte saved; only once quality
    has bottomed out does the sheet start losing pixels.
    """
    if len(data) <= limit:
        return data
    source = image or _open(data)
    quality = 85
    while quality >= MIN_JPEG_QUALITY:
        encoded = _encode(source, quality=quality)
        if len(encoded) <= limit:
            return encoded
        quality -= 10

    working = source
    encoded = _encode(working, quality=MIN_JPEG_QUALITY)
    # Each pass drops linear size by 20%, so area by ~36%; bounded so a pathological input
    # cannot spin here forever.
    for _ in range(12):
        if len(encoded) <= limit:
            return encoded
        width = max(320, int(working.width * 0.8))
        if width == working.width:
            break
        working = working.resize((width, max(1, round(working.height * width / working.width))), Image.LANCZOS)
        encoded = _encode(working, quality=MIN_JPEG_QUALITY)
    logger.warning("could not compress image under %d bytes; returning %d bytes", limit, len(encoded))
    return encoded


def _encode_clarity(image: Image.Image, mime_type: str, quality: int) -> bytes:
    """按高清晰度参数编码图片：JPEG 使用 4:4:4 色度采样保文字锐度，WebP 保留透明通道。"""
    buffer = BytesIO()
    if mime_type == "image/webp":
        target = image.convert("RGBA") if image.mode in {"RGBA", "LA", "P"} else image.convert("RGB")
        target.save(buffer, format="WEBP", quality=quality, method=4)
        return buffer.getvalue()
    if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, SHEET_BACKGROUND)
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        rgb = canvas
    else:
        rgb = image.convert("RGB")
    # 不开启 optimize=True，避免 Pillow 在高熵图片 + 4:4:4 采样下触发 libjpeg MAXBLOCK 溢出。
    rgb.save(buffer, format="JPEG", quality=quality, subsampling=0)
    return buffer.getvalue()


def _has_real_transparency(image: Image.Image) -> bool:
    if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
        alpha_min, _ = image.convert("RGBA").getchannel("A").getextrema()
        return alpha_min < 255
    return False


def compress_image_preserving_clarity(
    data: bytes,
    mime_type: str,
    *,
    limit: int = MAX_SHEET_BYTES,
) -> tuple[bytes, str, str]:
    """将超过 `limit` 的上传图片高清压缩至上限以内，未超限时原样返回。

    策略与前端一致：优先保留原分辨率并在 [82, 95] 区间二分寻找最高可用质量；
    仅当原分辨率 82 质量仍超限时才使用 LANCZOS 温和缩放并继续维持高画质。
    """
    normalized = mime_type.strip().lower()
    if normalized == "image/jpg":
        normalized = "image/jpeg"
    ext = "jpg" if normalized == "image/jpeg" else normalized.removeprefix("image/") or "png"
    if len(data) <= limit:
        return data, normalized, ext

    try:
        opened = Image.open(BytesIO(data))
        source = ImageOps.exif_transpose(opened)
        source.load()
    except Exception as exc:
        raise ValueError("invalid image data") from exc

    has_alpha = _has_real_transparency(source)
    preferred_mimes = ("image/webp", "image/jpeg") if (has_alpha or normalized == "image/webp") else ("image/jpeg",)

    def search_quality(img: Image.Image, target_mime: str, max_q: int, min_q: int, steps: int) -> tuple[bytes | None, int]:
        top = _encode_clarity(img, target_mime, max_q)
        if len(top) <= limit:
            return top, len(top)
        floor = _encode_clarity(img, target_mime, min_q)
        if len(floor) > limit:
            return None, len(floor)
        low, high, best = min_q, max_q, floor
        for _ in range(steps):
            mid = (low + high) // 2
            if mid <= low or mid >= high:
                break
            candidate = _encode_clarity(img, target_mime, mid)
            if len(candidate) <= limit:
                best = candidate
                low = mid
            else:
                high = mid
        return best, len(best)

    for target_mime in preferred_mimes:
        target_ext = "jpg" if target_mime == "image/jpeg" else "webp"
        hit, last_size = search_quality(source, target_mime, 95, 82, 4)
        if hit is not None:
            return hit, target_mime, target_ext

        working = source
        for _ in range(6):
            scale = min(0.9, max(0.45, math.sqrt((limit * 0.92) / max(1, last_size))))
            min_w = min(working.width, 320)
            min_h = min(working.height, 320)
            next_w = max(min_w, round(working.width * scale))
            next_h = max(min_h, round(working.height * scale))
            if next_w == working.width and working.width > min_w:
                next_w -= 1
            if next_h == working.height and working.height > min_h:
                next_h -= 1
            if next_w == working.width and next_h == working.height:
                break
            working = source.resize((next_w, next_h), Image.LANCZOS)
            hit, last_size = search_quality(working, target_mime, 94, 82, 3)
            if hit is not None:
                return hit, target_mime, target_ext

        for quality in (74, 66, 58):
            candidate = _encode_clarity(working, target_mime, quality)
            if len(candidate) <= limit:
                return candidate, target_mime, target_ext

        for _ in range(4):
            min_w = min(working.width, 320)
            min_h = min(working.height, 320)
            next_w = max(min_w, round(working.width * 0.75))
            next_h = max(min_h, round(working.height * 0.75))
            if next_w == working.width and next_h == working.height:
                break
            working = source.resize((next_w, next_h), Image.LANCZOS)
            for quality in (66, 58):
                candidate = _encode_clarity(working, target_mime, quality)
                if len(candidate) <= limit:
                    return candidate, target_mime, target_ext

    raise ValueError(f"image could not be compressed under {limit // (1024 * 1024)}MB")


# Fixed output format for concatenation. Sources come from local voice-audition providers at
# different sample rates and codecs, so a stream copy would produce a file that plays only
# up to the first boundary — everything is re-encoded to one format instead.
CONCAT_SAMPLE_RATE = 24_000
CONCAT_BITRATE = "128k"
CONCAT_TIMEOUT_SECONDS = 120


def _ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise RuntimeError("ffmpeg is required to merge audio; install it or use the provided Docker image")
    return path


def concat_audio(sources: list[bytes], *, extension: str = "mp3") -> bytes:
    """Join clips end to end into one track.

    Used for the voice sheet: every voice in the show introducing itself, in order, as a
    single reference the video model can listen through.
    """
    if not sources:
        raise ValueError("no audio to merge")
    ffmpeg = _ffmpeg()
    with tempfile.TemporaryDirectory(prefix="sceneflow-concat-") as directory:
        root = Path(directory)
        parts = []
        for index, data in enumerate(sources):
            part = root / f"{index:04d}.{extension}"
            part.write_bytes(data)
            parts.append(part)
        # The concat demuxer takes a list file, and its paths must be quoted for names the
        # shell would otherwise split. These are generated names, but the quoting is free.
        listing = root / "parts.txt"
        listing.write_text("".join(f"file '{part.as_posix()}'\n" for part in parts), encoding="utf-8")
        output = root / "merged.mp3"
        result = subprocess.run(
            [
                ffmpeg, "-nostdin", "-y",
                "-f", "concat", "-safe", "0", "-i", str(listing),
                "-ac", "1", "-ar", str(CONCAT_SAMPLE_RATE), "-b:a", CONCAT_BITRATE,
                str(output),
            ],
            check=False,
            capture_output=True,
            timeout=CONCAT_TIMEOUT_SECONDS,
        )
        if result.returncode != 0 or not output.is_file():
            detail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            raise RuntimeError(f"failed to merge audio: {detail[0][:220]}")
        return output.read_bytes()


CONCAT_VIDEO_TIMEOUT_SECONDS = 900


def _probe_video_audio_and_duration(path: Path) -> tuple[bool, float]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return False, 0.0
    try:
        cmd = [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=index,codec_type,duration",
            "-of",
            "json",
            str(path),
        ]
        res = subprocess.run(cmd, capture_output=True, check=False, timeout=15)
        if res.returncode != 0:
            return False, 0.0
        data = json.loads(res.stdout)
        streams = data.get("streams") or []
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        duration_str = (data.get("format") or {}).get("duration")
        duration = float(duration_str) if duration_str else 0.0
        if duration <= 0.0:
            for s in streams:
                if s.get("duration"):
                    try:
                        parsed = float(s["duration"])
                        if parsed > 0:
                            duration = parsed
                            break
                    except (ValueError, TypeError):
                        pass
        return has_audio, duration
    except Exception as exc:
        logger.warning("failed to probe video %s: %s", path, exc)
        return False, 0.0


def concat_videos(sources: list[bytes], *, width: int, height: int, fps: int) -> bytes:
    """Join clips end to end into one MP4, normalising every clip to the same geometry and audio.

    Always re-encoded, never stream-copied. Clips come from different models and settings,
    and the concat demuxer silently produces a file that plays only up to the first mismatch
    — which looks like a truncated export rather than an error. Scaling letterboxes rather
    than crops, so nothing the user framed gets cut off. Audio from each clip is normalized
    and stitched together; silent clips are padded with silence to maintain synchronization.
    """
    if not sources:
        raise ValueError("no video to merge")
    ffmpeg = _ffmpeg()
    scale = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
        f"setsar=1,fps={fps}"
    )
    with tempfile.TemporaryDirectory(prefix="sceneflow-video-") as directory:
        root = Path(directory)
        parts = []
        for index, data in enumerate(sources):
            part = root / f"{index:04d}.mp4"
            part.write_bytes(data)
            parts.append(part)

        clips_info = [_probe_video_audio_and_duration(part) for part in parts]
        any_audio = any(has_audio for has_audio, _ in clips_info)

        command = [ffmpeg, "-nostdin", "-y"]
        for part in parts:
            command += ["-i", str(part)]

        chains = []
        v_inputs = []
        a_inputs = []
        for index, (has_audio, duration) in enumerate(clips_info):
            chains.append(f"[{index}:v]{scale}[v{index}];")
            v_inputs.append(f"[v{index}]")
            if any_audio:
                if has_audio:
                    if duration > 0:
                        chains.append(
                            f"[{index}:a]aformat=sample_rates=44100:channel_layouts=stereo,aresample=async=1,apad,atrim=0:{duration:.3f}[a{index}];"
                        )
                    else:
                        chains.append(
                            f"[{index}:a]aformat=sample_rates=44100:channel_layouts=stereo,aresample=async=1[a{index}];"
                        )
                else:
                    safe_duration = duration if duration > 0 else 5.0
                    chains.append(
                        f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{safe_duration:.3f}[a{index}];"
                    )
                a_inputs.append(f"[a{index}]")

        output = root / "merged.mp4"
        if any_audio:
            concat_inputs = "".join(f"{v}{a}" for v, a in zip(v_inputs, a_inputs))
            filter_complex = "".join(chains) + f"{concat_inputs}concat=n={len(parts)}:v=1:a=1[vout][aout]"
            command += [
                "-filter_complex", filter_complex,
                "-map", "[vout]",
                "-map", "[aout]",
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                str(output),
            ]
        else:
            concat_inputs = "".join(v_inputs)
            filter_complex = "".join(chains) + f"{concat_inputs}concat=n={len(parts)}:v=1:a=0[vout]"
            command += [
                "-filter_complex", filter_complex,
                "-map", "[vout]",
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                str(output),
            ]

        result = subprocess.run(command, check=False, capture_output=True, timeout=CONCAT_VIDEO_TIMEOUT_SECONDS)
        if result.returncode != 0 or not output.is_file():
            detail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            raise RuntimeError(f"failed to merge video: {detail[0][:220]}")
        return output.read_bytes()
