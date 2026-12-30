import io
import os
import struct
import tempfile
import unittest

from PIL import Image, ImageCms, ImageOps
from PIL.ExifTags import GPSTAGS, TAGS
from PIL.PngImagePlugin import PngInfo

import app as cdn


def _srgb_icc():
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _gps_exif(orientation=6):
    exif = Image.Exif()
    exif[0x010F] = "SecretCamMake"
    exif[0x0110] = "SecretCamModel"
    exif[0x0131] = "SecretSoftware"
    exif[0x0132] = "2024:01:02 03:04:05"
    exif[0x0112] = orientation
    exif[0xA431] = "SERIAL123456"
    exif[0x9003] = "2024:01:02 03:04:05"
    exif[0x8825] = {
        1: "N",
        2: (37.0, 46.0, 30.0),
        3: "W",
        4: (122.0, 25.0, 10.0),
    }
    return exif


def _insert_jpeg_segment(data, marker, payload):
    segment = bytes((0xFF, marker)) + struct.pack(">H", len(payload) + 2) + payload
    return data[:2] + segment + data[2:]


def _make_gps_jpeg(path, orientation=6, progressive=False):
    img = Image.new("RGB", (64, 32), (200, 40, 40))
    img.putpixel((0, 0), (1, 2, 3))
    img.putpixel((63, 31), (250, 251, 252))
    img.save(
        path,
        format="JPEG",
        quality=90,
        exif=_gps_exif(orientation),
        icc_profile=_srgb_icc(),
        progressive=progressive,
    )
    with open(path, "rb") as fh:
        data = fh.read()
    data = _insert_jpeg_segment(
        data, 0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta>GPS 37.775,-122.419</x:xmpmeta>"
    )
    data = _insert_jpeg_segment(data, 0xFE, b"Private comment: home address")
    data = _insert_jpeg_segment(data, 0xED, b"Photoshop 3.0\x00IPTC-CITY:SecretCity")
    with open(path, "wb") as fh:
        fh.write(data)
    return img


def _exif_summary(blob):
    im = Image.open(io.BytesIO(blob))
    exif = im.getexif()
    tags = {TAGS.get(k, k): v for k, v in exif.items()}
    gps = exif.get_ifd(0x8825) if exif else {}
    gps_tags = {GPSTAGS.get(k, k): v for k, v in gps.items()} if gps else {}
    return im, tags, gps_tags


class PrivacyServeTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.images = self._tmpdir.name
        self._orig_images = cdn.IMAGES_DIR
        cdn.IMAGES_DIR = self.images
        self.client = cdn.app.test_client()

    def tearDown(self):
        cdn.IMAGES_DIR = self._orig_images
        self._tmpdir.cleanup()

    def _write(self, name, data=None, writer=None):
        path = os.path.join(self.images, name)
        if writer:
            writer(path)
        else:
            with open(path, "wb") as fh:
                fh.write(data)
        return path

    def test_original_jpeg_strips_gps_exif_keeps_orientation_icc_and_pixels(self):
        path = self._write("gps.jpg", writer=_make_gps_jpeg)
        with open(path, "rb") as fh:
            stored = fh.read()
        stored_im, stored_tags, stored_gps = _exif_summary(stored)
        self.assertEqual(stored_tags.get("Make"), "SecretCamMake")
        self.assertIn("GPSLatitude", stored_gps)

        resp = self.client.get("/gps.jpg")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/jpeg")
        served = resp.data
        self.assertNotEqual(served, stored)

        for needle in (
            b"SecretCamMake",
            b"SecretCamModel",
            b"SERIAL123456",
            b"SecretCity",
            b"GPS 37.775",
            b"home address",
            b"http://ns.adobe.com/xap",
        ):
            self.assertNotIn(needle, served)

        served_im, tags, gps = _exif_summary(served)
        self.assertEqual(gps, {})
        self.assertNotIn("Make", tags)
        self.assertNotIn("Model", tags)
        self.assertNotIn("BodySerialNumber", tags)
        self.assertNotIn("DateTime", tags)
        self.assertNotIn("DateTimeOriginal", tags)
        self.assertEqual(tags.get("Orientation"), 6)
        self.assertEqual(served_im.size, stored_im.size)
        self.assertEqual(served_im.tobytes(), stored_im.tobytes())
        self.assertEqual(served_im.info.get("icc_profile"), stored_im.info.get("icc_profile"))

        displayed = ImageOps.exif_transpose(served_im)
        original_displayed = ImageOps.exif_transpose(stored_im)
        self.assertEqual(displayed.size, (32, 64))
        self.assertEqual(displayed.tobytes(), original_displayed.tobytes())

    def test_progressive_jpeg_strips_metadata(self):
        self._write("prog.jpg", writer=lambda p: _make_gps_jpeg(p, progressive=True))
        resp = self.client.get("/prog.jpg")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(b"SecretCamMake", resp.data)
        im, tags, gps = _exif_summary(resp.data)
        self.assertEqual(gps, {})
        self.assertEqual(tags.get("Orientation"), 6)
        self.assertEqual(im.size, (64, 32))

    def test_clean_jpeg_is_unchanged(self):
        path = os.path.join(self.images, "clean.jpg")
        Image.new("RGB", (20, 10), (9, 8, 7)).save(path, format="JPEG", quality=90)
        with open(path, "rb") as fh:
            stored = fh.read()
        resp = self.client.get("/clean.jpg")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, stored)

    def test_resized_variant_still_webp_without_exif(self):
        self._write("gps.jpg", writer=_make_gps_jpeg)
        resp = self.client.get("/gps.jpg?w=32")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/webp")
        self.assertNotIn(b"SecretCamMake", resp.data)
        im = Image.open(io.BytesIO(resp.data))
        self.assertEqual(im.format, "WEBP")
        self.assertEqual(im.size, (32, 64))
        self.assertFalse(im.getexif())

    def test_png_strips_text_and_exif_keeps_icc(self):
        path = os.path.join(self.images, "meta.png")
        info = PngInfo()
        info.add_text("Comment", "secret-png-comment")
        img = Image.new("RGB", (12, 8), (10, 20, 30))
        img.putpixel((0, 0), (1, 2, 3))
        img.save(path, format="PNG", pnginfo=info, icc_profile=_srgb_icc(), exif=_gps_exif(6))
        with open(path, "rb") as fh:
            stored = fh.read()
        self.assertIn(b"secret-png-comment", stored)
        self.assertIn(b"SecretCamMake", stored)

        resp = self.client.get("/meta.png")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/png")
        self.assertNotIn(b"secret-png-comment", resp.data)
        self.assertNotIn(b"SecretCamMake", resp.data)
        self.assertNotIn(b"SERIAL123456", resp.data)
        served = Image.open(io.BytesIO(resp.data))
        original = Image.open(io.BytesIO(stored))
        self.assertEqual(served.tobytes(), original.tobytes())
        self.assertEqual(served.info.get("icc_profile"), original.info.get("icc_profile"))
        self.assertEqual(served.getexif().get(0x0112), 6)
        self.assertFalse(served.getexif().get_ifd(0x8825))

    def test_svg_and_other_assets_are_unchanged(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><text>keep-me</text></svg>'
        self._write("icon.svg", svg)
        self._write("notes.txt", b"plain asset")
        svg_resp = self.client.get("/icon.svg")
        self.assertEqual(svg_resp.status_code, 200)
        self.assertEqual(svg_resp.data, svg)
        txt_resp = self.client.get("/notes.txt")
        self.assertEqual(txt_resp.status_code, 200)
        self.assertEqual(txt_resp.data, b"plain asset")

        placeholder = self.client.get("/placeholder.svg")
        # placeholder lives in the real images dir, not the temp dir
        self.assertEqual(placeholder.status_code, 404)

        cdn.IMAGES_DIR = self._orig_images
        real = self.client.get("/placeholder.svg")
        self.assertEqual(real.status_code, 200)
        self.assertIn(b"<svg", real.data)
        cdn.IMAGES_DIR = self.images

    def test_animated_gif_stays_animated_and_drops_comment(self):
        path = os.path.join(self.images, "anim.gif")
        frames = [
            Image.new("RGB", (10, 10), (255, 0, 0)),
            Image.new("RGB", (10, 10), (0, 255, 0)),
        ]
        frames[0].save(
            path,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=80,
            loop=0,
            comment=b"secret-gif-comment",
        )
        with open(path, "rb") as fh:
            stored = fh.read()
        self.assertIn(b"secret-gif-comment", stored)

        resp = self.client.get("/anim.gif")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/gif")
        self.assertNotIn(b"secret-gif-comment", resp.data)
        im = Image.open(io.BytesIO(resp.data))
        self.assertTrue(getattr(im, "is_animated", False))
        self.assertEqual(im.n_frames, 2)

    def test_animated_webp_stays_animated_and_strips_exif(self):
        path = os.path.join(self.images, "anim.webp")
        frames = [
            Image.new("RGB", (10, 10), (255, 0, 0)),
            Image.new("RGB", (10, 10), (0, 0, 255)),
        ]
        frames[0].save(
            path,
            format="WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=80,
            loop=0,
            exif=_gps_exif(1),
        )
        with open(path, "rb") as fh:
            stored = fh.read()
        stored_im = Image.open(io.BytesIO(stored))
        self.assertTrue(stored_im.is_animated)
        self.assertEqual(stored_im.n_frames, 2)

        resp = self.client.get("/anim.webp")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/webp")
        self.assertNotIn(b"SecretCamMake", resp.data)
        im = Image.open(io.BytesIO(resp.data))
        self.assertTrue(im.is_animated)
        self.assertEqual(im.n_frames, 2)
        self.assertFalse(im.getexif())

    def test_bmp_original_still_served(self):
        path = os.path.join(self.images, "plain.bmp")
        Image.new("RGB", (8, 8), (1, 2, 3)).save(path, format="BMP")
        with open(path, "rb") as fh:
            stored = fh.read()
        resp = self.client.get("/plain.bmp")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, stored)

    def test_dashboard_still_lists_files(self):
        self._write("gps.jpg", writer=_make_gps_jpeg)
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"gps.jpg", resp.data)


if __name__ == "__main__":
    unittest.main()
