"""Unit tests for the pure image operations. Run with: python -m pytest tests -v"""
import io
import os
import sys
import unittest

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "processor"))
import imageops  # noqa: E402


def make_image_bytes(size=(800, 600), mode="RGB", fmt="JPEG", color=(30, 90, 160), exif=None):
    img = Image.new(mode, size, color)
    buffer = io.BytesIO()
    kwargs = {"exif": exif} if exif is not None else {}
    img.save(buffer, fmt, **kwargs)
    return buffer.getvalue()


class InspectTests(unittest.TestCase):
    def test_accepts_jpeg_png_webp(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            info = imageops.inspect(make_image_bytes(fmt=fmt))
            self.assertEqual(info, {"format": fmt, "width": 800, "height": 600})

    def test_rejects_non_image(self):
        with self.assertRaises(imageops.ValidationError):
            imageops.inspect(b"this is definitely not an image")

    def test_rejects_unsupported_format(self):
        with self.assertRaises(imageops.ValidationError):
            imageops.inspect(make_image_bytes(fmt="GIF", mode="P", color=1))

    def test_rejects_too_many_pixels(self):
        with self.assertRaises(imageops.ValidationError):
            imageops.inspect(make_image_bytes(size=(1000, 1000)), max_pixels=500_000)

    def test_rejects_truncated_file(self):
        data = make_image_bytes(fmt="PNG")
        with self.assertRaises(imageops.ValidationError):
            imageops.inspect(data[: len(data) // 2])

    def test_exif_orientation_swaps_reported_size(self):
        exif = Image.Exif()
        exif[274] = 6  # rotate 90 degrees
        info = imageops.inspect(make_image_bytes(size=(800, 600), exif=exif))
        self.assertEqual((info["width"], info["height"]), (600, 800))


class ResizeTests(unittest.TestCase):
    def test_thumbnail_fits_and_keeps_aspect_ratio(self):
        img = imageops.load(make_image_bytes(size=(4000, 3000)))
        small = imageops.resize_to_fit(img, 320)
        self.assertEqual(small.size, (320, 240))

    def test_never_upscales(self):
        img = imageops.load(make_image_bytes(size=(200, 100)))
        self.assertEqual(imageops.resize_to_fit(img, 1920).size, (200, 100))

    def test_load_applies_exif_orientation(self):
        exif = Image.Exif()
        exif[274] = 6
        img = imageops.load(make_image_bytes(size=(800, 600), exif=exif))
        self.assertEqual(img.size, (600, 800))


class EncodeTests(unittest.TestCase):
    def test_all_output_formats_round_trip(self):
        img = Image.new("RGB", (64, 48), (200, 10, 10))
        for fmt, (content_type, ext) in imageops.OUTPUT_FORMATS.items():
            data, got_type, got_ext = imageops.encode(img, fmt)
            self.assertEqual((got_type, got_ext), (content_type, ext))
            self.assertEqual(Image.open(io.BytesIO(data)).format, fmt)

    def test_jpeg_flattens_transparency(self):
        rgba = Image.new("RGBA", (32, 32), (255, 0, 0, 0))  # fully transparent
        data, _, _ = imageops.encode(rgba, "JPEG")
        pixel = Image.open(io.BytesIO(data)).convert("RGB").getpixel((16, 16))
        self.assertTrue(all(channel > 240 for channel in pixel), pixel)  # white background

    def test_unknown_format_rejected(self):
        with self.assertRaises(ValueError):
            imageops.encode(Image.new("RGB", (8, 8)), "BMP")


class WatermarkTests(unittest.TestCase):
    def test_changes_pixels_in_bottom_right_only(self):
        base = Image.new("RGB", (800, 600), (20, 20, 20))
        marked = imageops.apply_watermark(base, "Serverless Image Pipeline").convert("RGB")
        self.assertEqual(marked.size, base.size)
        self.assertEqual(marked.getpixel((10, 10)), (20, 20, 20))  # top-left untouched
        corner = marked.crop((400, 500, 800, 600))
        self.assertNotEqual(corner.tobytes(), base.crop((400, 500, 800, 600)).tobytes())

    def test_long_text_on_small_image_does_not_crash(self):
        marked = imageops.apply_watermark(Image.new("RGB", (60, 40), (0, 0, 0)), "A very long watermark text")
        self.assertEqual(marked.size, (60, 40))


class MetadataTests(unittest.TestCase):
    def test_extracts_basics_and_camera(self):
        exif = Image.Exif()
        exif[271] = "ACME"
        exif[272] = "Cam 3000"
        info = imageops.extract_metadata(make_image_bytes(size=(2000, 1000), exif=exif))
        self.assertEqual(info["format"], "JPEG")
        self.assertEqual((info["width"], info["height"]), (2000, 1000))
        self.assertEqual(info["megapixels"], 2.0)
        self.assertEqual(info["camera"], "ACME Cam 3000")

    def test_gps_is_never_returned(self):
        exif = Image.Exif()
        exif[271] = "ACME"
        gps = exif.get_ifd(0x8825)
        gps[2] = (30.0, 3.0, 8.0)  # GPSLatitude
        gps[1] = "N"
        info = imageops.extract_metadata(make_image_bytes(exif=exif))
        self.assertNotIn("gps", {key.lower() for key in info})
        self.assertNotIn("30", str(info))

    def test_image_without_exif(self):
        info = imageops.extract_metadata(make_image_bytes(fmt="PNG"))
        self.assertNotIn("camera", info)
        self.assertNotIn("takenAt", info)


if __name__ == "__main__":
    unittest.main()
