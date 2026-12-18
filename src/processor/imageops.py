"""Pure image operations (no AWS calls) so they can be unit tested locally with only Pillow installed."""
import io

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}

# format -> (content type, file extension)
OUTPUT_FORMATS = {
    "WEBP": ("image/webp", "webp"),
    "JPEG": ("image/jpeg", "jpg"),
    "PNG": ("image/png", "png"),
}

# EXIF tag ids we keep. GPS data is deliberately never read or stored (privacy).
EXIF_MAKE = 271
EXIF_MODEL = 272
EXIF_ORIENTATION = 274
EXIF_IFD_POINTER = 0x8769
EXIF_DATETIME_ORIGINAL = 36867


class ValidationError(Exception):
    """Raised for uploads that must be rejected. Step Functions sees the error name 'ValidationError'."""


def _oriented_size(img):
    """Width/height as displayed, i.e. after applying the EXIF orientation."""
    width, height = img.size
    if img.getexif().get(EXIF_ORIENTATION) in (5, 6, 7, 8):
        return height, width
    return width, height


def inspect(data, max_pixels=50_000_000):
    """Validate an uploaded file and return {"format", "width", "height"}.

    Rejects non-images, unsupported formats, corrupt files and suspiciously large pixel counts
    (decompression bombs) before any expensive decoding happens.
    """
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = probe.format
            width, height = _oriented_size(probe)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise ValidationError(f"File is not a readable image: {exc}") from exc

    if fmt not in ALLOWED_FORMATS:
        raise ValidationError(f"Unsupported image format {fmt}; allowed: {', '.join(sorted(ALLOWED_FORMATS))}")
    if width * height > max_pixels:
        raise ValidationError(f"Image is {width}x{height} pixels, above the limit of {max_pixels} pixels")

    try:
        with Image.open(io.BytesIO(data)) as check:
            check.verify()  # structural integrity check
    except Exception as exc:  # noqa: BLE001 - Pillow raises many different exception types
        raise ValidationError(f"Image file is corrupt: {exc}") from exc

    return {"format": fmt, "width": width, "height": height}


def load(data):
    """Fully decode an image and apply the EXIF orientation so it displays upright."""
    img = Image.open(io.BytesIO(data))
    img.load()
    return ImageOps.exif_transpose(img)


def resize_to_fit(img, max_px):
    """Scale down so the longest side is at most max_px. Keeps the aspect ratio, never upscales."""
    result = img.copy()
    result.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
    return result


def _has_alpha(img):
    return img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)


def _prepare_for(img, fmt):
    if fmt == "JPEG":
        if _has_alpha(img):  # JPEG has no alpha channel: flatten onto white
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            return background
        return img if img.mode == "RGB" else img.convert("RGB")
    if img.mode in ("RGB", "RGBA"):
        return img
    return img.convert("RGBA" if _has_alpha(img) else "RGB")


def encode(img, fmt="WEBP", quality=85):
    """Encode to bytes. Returns (bytes, content_type, extension). Metadata (EXIF, GPS) is not carried over."""
    fmt = fmt.upper()
    if fmt not in OUTPUT_FORMATS:
        raise ValueError(f"Unsupported output format: {fmt}")
    content_type, extension = OUTPUT_FORMATS[fmt]
    prepared = _prepare_for(img, fmt)

    options = {}
    if fmt == "JPEG":
        options = {"quality": quality, "optimize": True, "progressive": True}
    elif fmt == "WEBP":
        options = {"quality": quality, "method": 4}
    elif fmt == "PNG":
        options = {"compress_level": 6}

    buffer = io.BytesIO()
    prepared.save(buffer, fmt, **options)
    return buffer.getvalue(), content_type, extension


def _load_font(size):
    try:
        return ImageFont.load_default(size=size)  # scalable font, Pillow >= 10.1
    except TypeError:  # very old Pillow: fixed-size bitmap font
        return ImageFont.load_default()


def apply_watermark(img, text, opacity=0.6):
    """Draw semi-transparent text with a soft shadow in the bottom-right corner."""
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (255, 255, 255, 0))
    draw = ImageDraw.Draw(overlay)

    shortest = min(base.size)
    font = _load_font(max(14, int(shortest * 0.04)))
    margin = max(8, int(shortest * 0.02))
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    x = max(margin, base.width - (right - left) - margin) - left
    y = max(margin, base.height - (bottom - top) - margin) - top

    alpha = int(255 * opacity)
    draw.text((x + 1, y + 1), text, font=font, fill=(0, 0, 0, alpha))  # shadow keeps it readable on bright images
    draw.text((x, y), text, font=font, fill=(255, 255, 255, alpha))
    return Image.alpha_composite(base, overlay)


def extract_metadata(data):
    """Dimensions, format and a few harmless EXIF fields. GPS location is intentionally excluded."""
    with Image.open(io.BytesIO(data)) as img:
        width, height = _oriented_size(img)
        info = {
            "format": img.format,
            "width": width,
            "height": height,
            "megapixels": round(width * height / 1_000_000, 2),
        }
        exif = img.getexif()
        camera = " ".join(
            str(part).strip() for part in (exif.get(EXIF_MAKE), exif.get(EXIF_MODEL)) if part
        ).strip()
        if camera:
            info["camera"] = camera
        taken = exif.get_ifd(EXIF_IFD_POINTER).get(EXIF_DATETIME_ORIGINAL)
        if taken:
            info["takenAt"] = str(taken).strip()
    return info
