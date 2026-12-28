from __future__ import annotations

from pathlib import Path
from struct import error as StructError

import exifread
from exifread.core.exceptions import ExifError

MEDIA_TYPES = {
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
MAX_EMBEDDED_JPEG_BYTES = 12 * 1024**2
EXIF_ERRORS = (ExifError, OSError, ValueError, EOFError, OverflowError, IndexError, StructError)


def camera_model(path: Path) -> str | None:
    try:
        with path.open("rb") as source:
            tags = exifread.process_file(
                source, stop_tag="Model", details=False, extract_thumbnail=False,
                builtin_types=True,
            )
    except EXIF_ERRORS:
        return None
    model = tags.get("Image Model")
    if not isinstance(model, str):
        return None
    return model.replace("\0", "").strip()[:120] or None


def embedded_jpeg(path: Path, size: int) -> bytes | None:
    """Read the largest bounded JPEG referenced by a camera file's TIFF/EXIF tags."""
    offset_suffix = " JPEGInterchangeFormat"
    try:
        with path.open("rb") as source:
            tags = exifread.process_file(
                source, details=False, extract_thumbnail=False, builtin_types=True
            )
            candidates = []
            for name, offset in tags.items():
                if not name.endswith(offset_suffix) or type(offset) is not int:
                    continue
                length = tags.get(f"{name}Length")
                if (
                    type(length) is int and 4 <= length <= MAX_EMBEDDED_JPEG_BYTES
                    and 0 < offset <= size - length
                ):
                    candidates.append((length, offset))
            for length, offset in sorted(candidates, reverse=True):
                source.seek(offset)
                if source.read(3) != b"\xff\xd8\xff":
                    continue
                source.seek(offset)
                jpeg = source.read(length)
                if len(jpeg) == length:
                    return jpeg
    except EXIF_ERRORS:
        return None
    return None
