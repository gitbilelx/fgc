import hashlib
import io
import mimetypes
import os
import struct
import zlib
from datetime import datetime, timezone
from urllib.parse import urlparse
from flask import Flask, abort, make_response, render_template, request, send_file, send_from_directory
from werkzeug.utils import safe_join

try:
    from PIL import Image, ImageOps
    HAS_PILLOW = True
except ImportError:
    HAS_PILLOW = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IMAGES_DIR = os.path.join(BASE_DIR, "images")
os.makedirs(IMAGES_DIR, exist_ok=True)

template_dir = os.path.join(BASE_DIR, "templates")
if not os.path.isdir(template_dir):
    template_dir = BASE_DIR

app = Flask(__name__, template_folder=template_dir)

# ==============================================================================
# CONFIGURATION (Change placeholders below or set via Vercel Environment Vars)
# ==============================================================================
SITE_NAME = os.environ.get("SITE_NAME", "cdn")
GITHUB_URL = os.environ.get("GITHUB_URL", "https://github.com/your-username/your-repo")

# Comma-separated allowed domains for hotlink & CORS protection (subdomains match automatically).
# Leave empty ("*") to allow any website to embed your images.
ALLOWED_DOMAINS = [
    d.strip().lower()
    for d in os.environ.get("ALLOWED_DOMAINS", "yourdomain.com,vercel.app,localhost,127.0.0.1").split(",")
    if d.strip()
]

# Optional secret key to lock the "/" dashboard (e.g. visit /?key=your_secret once).
# Leave empty to keep the "/" dashboard public.
ADMIN_KEY = os.environ.get("ADMIN_KEY", "").strip()

RESIZABLE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
# Raster formats that can carry EXIF/XMP/IPTC. SVG and other assets are left unchanged.
STRIP_META_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

# JPEG APPn/COM segments that commonly hold privacy-sensitive metadata.
# Keep APP0 (JFIF), APP2 (ICC), and APP14 (Adobe color transform).
_JPEG_DROP_MARKERS = {0xE1, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xEB, 0xEC, 0xED, 0xEF, 0xFE}
_PNG_DROP_CHUNKS = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}
_WEBP_DROP_CHUNKS = {b"EXIF", b"XMP "}
_GIF_ANIM_APPS = {b"NETSCAPE2.0", b"ANIMEXTS1.0"}


def format_size(size_bytes: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size_bytes < 1024 or unit == "GB":
            return f"{size_bytes:.1f} {unit}" if unit != "B" else f"{size_bytes} B"
        size_bytes /= 1024
    return f"{size_bytes:.1f} GB"


def is_allowed_host(hostname: str) -> bool:
    if not hostname or "*" in ALLOWED_DOMAINS:
        return True
    hostname = hostname.split(":")[0].lower()
    if hostname == request.host.split(":")[0].lower():
        return True
    return any(hostname == d or hostname.endswith("." + d) for d in ALLOWED_DOMAINS)


def _read_exif_orientation(exif: bytes):
    """Return EXIF orientation (1-8) from a TIFF/EXIF blob, or None."""
    if exif.startswith(b"Exif\x00\x00"):
        exif = exif[6:]
    if len(exif) < 8:
        return None
    if exif[:2] == b"II":
        order = "<"
    elif exif[:2] == b"MM":
        order = ">"
    else:
        return None
    try:
        if struct.unpack(order + "H", exif[2:4])[0] != 42:
            return None
        offset = struct.unpack(order + "I", exif[4:8])[0]
        if offset + 2 > len(exif):
            return None
        count = struct.unpack(order + "H", exif[offset:offset + 2])[0]
        pos = offset + 2
        for _ in range(count):
            if pos + 12 > len(exif):
                return None
            tag, typ, nvals = struct.unpack(order + "HHI", exif[pos:pos + 8])
            if tag == 0x0112 and typ == 3 and nvals >= 1:
                value = struct.unpack(order + "H", exif[pos + 8:pos + 10])[0]
                return value if 1 <= value <= 8 else None
            pos += 12
    except struct.error:
        return None
    return None


def _orientation_tiff(orientation: int) -> bytes:
    """Minimal little-endian TIFF IFD containing only the Orientation tag."""
    return (
        b"II*\x00"
        + struct.pack("<I", 8)
        + struct.pack("<H", 1)
        + struct.pack("<HHI", 0x0112, 3, 1)
        + struct.pack("<H", orientation)
        + b"\x00\x00"
        + struct.pack("<I", 0)
    )


def _jpeg_orientation_app1(orientation: int) -> bytes:
    payload = b"Exif\x00\x00" + _orientation_tiff(orientation)
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _jpeg_entropy_end(data: bytes, start: int) -> int:
    """Return index of the next real marker after SOS entropy-coded bytes."""
    i = start
    n = len(data)
    while i < n:
        if data[i] != 0xFF:
            i += 1
            continue
        j = i + 1
        while j < n and data[j] == 0xFF:
            j += 1
        if j >= n:
            return n
        marker = data[j]
        if marker == 0x00 or 0xD0 <= marker <= 0xD7:
            i = j + 1
            continue
        return i
    return n


def strip_jpeg_metadata(data: bytes) -> bytes:
    """Losslessly drop JPEG EXIF/XMP/IPTC/comments; keep ICC and orientation."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return data
    try:
        i = 2
        n = len(data)
        kept = []
        orientation = None
        dropped = False
        saw_sos = False
        while i < n:
            if data[i] != 0xFF:
                return data
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                return data
            marker = data[i]
            i += 1
            if marker == 0xD9:  # EOI
                kept.append(b"\xff\xd9")
                break
            if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
                kept.append(bytes((0xFF, marker)))
                continue
            if i + 2 > n:
                return data
            seglen = struct.unpack(">H", data[i:i + 2])[0]
            if seglen < 2 or i + seglen > n:
                return data
            payload = data[i + 2:i + seglen]
            segment = data[i - 2:i + seglen]
            i += seglen
            if marker == 0xDA:  # SOS: copy header + entropy, then continue
                saw_sos = True
                end = _jpeg_entropy_end(data, i)
                kept.append(segment + data[i:end])
                i = end
                continue
            if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
                orientation = _read_exif_orientation(payload) or orientation
            if marker in _JPEG_DROP_MARKERS:
                dropped = True
                continue
            kept.append(segment)
        if not dropped and (orientation is None or orientation == 1):
            return data
        if not saw_sos:
            return data
        out = bytearray(b"\xff\xd8")
        keep_orient = orientation is not None and orientation != 1
        inserted_orient = not keep_orient
        for segment in kept:
            if not inserted_orient and not segment.startswith(b"\xff\xe0"):
                out.extend(_jpeg_orientation_app1(orientation))
                inserted_orient = True
            out.extend(segment)
        if not inserted_orient:
            return data
        return bytes(out)
    except Exception:
        return data


def strip_png_metadata(data: bytes) -> bytes:
    """Drop PNG text/EXIF/time chunks; keep ICC. Preserve orientation via a minimal eXIf."""
    sig = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(sig):
        return data
    try:
        i = 8
        n = len(data)
        chunks = []
        orientation = None
        dropped = False
        saw_iend = False
        while i + 12 <= n:
            length = struct.unpack(">I", data[i:i + 4])[0]
            ctype = data[i + 4:i + 8]
            end = i + 12 + length
            if end > n:
                return data
            chunk = data[i:end]
            cdata = data[i + 8:i + 8 + length]
            i = end
            if ctype == b"eXIf":
                orientation = _read_exif_orientation(cdata) or orientation
            if ctype in _PNG_DROP_CHUNKS:
                dropped = True
                if ctype == b"IEND":
                    saw_iend = True
                    chunks.append(chunk)
                    break
                continue
            chunks.append(chunk)
            if ctype == b"IEND":
                saw_iend = True
                break
        if not saw_iend:
            return data
        keep_orient = orientation is not None and orientation != 1
        if not dropped and not keep_orient:
            return data
        if not dropped and keep_orient:
            return data
        out = bytearray(sig)
        inserted = False
        for chunk in chunks:
            ctype = chunk[4:8]
            if keep_orient and not inserted and ctype in {b"IDAT", b"IEND"}:
                out.extend(_png_chunk(b"eXIf", _orientation_tiff(orientation)))
                inserted = True
            out.extend(chunk)
        return bytes(out)
    except Exception:
        return data


def strip_webp_metadata(data: bytes) -> bytes:
    """Drop WebP EXIF/XMP chunks; keep ICCP and animation. Preserve orientation."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return data
    try:
        i = 12
        n = len(data)
        chunks = []
        orientation = None
        dropped = False
        while i + 8 <= n:
            fourcc = data[i:i + 4]
            size = struct.unpack("<I", data[i + 4:i + 8])[0]
            payload_end = i + 8 + size
            padded_end = payload_end + (size & 1)
            if payload_end > n:
                return data
            payload = data[i + 8:payload_end]
            raw = data[i:min(padded_end, n)]
            i = padded_end
            if fourcc == b"EXIF":
                orientation = _read_exif_orientation(payload) or orientation
            if fourcc in _WEBP_DROP_CHUNKS:
                dropped = True
                continue
            chunks.append((fourcc, payload, raw))
        keep_orient = orientation is not None and orientation != 1
        if not dropped:
            return data
        body = bytearray()
        for fourcc, payload, raw in chunks:
            if fourcc == b"VP8X" and len(payload) >= 1:
                flags = payload[0]
                flags &= ~0x04  # clear XMP
                if keep_orient:
                    flags |= 0x08  # EXIF present
                else:
                    flags &= ~0x08
                payload = bytes((flags,)) + payload[1:]
                pad = b"\x00" if len(payload) & 1 else b""
                body.extend(fourcc + struct.pack("<I", len(payload)) + payload + pad)
            else:
                chunk = raw if len(raw) >= 8 else fourcc + struct.pack("<I", len(payload)) + payload
                if len(chunk) & 1:
                    chunk += b"\x00"
                body.extend(chunk)
        if keep_orient:
            exif = _orientation_tiff(orientation)
            pad = b"\x00" if len(exif) & 1 else b""
            body.extend(b"EXIF" + struct.pack("<I", len(exif)) + exif + pad)
        riff_size = 4 + len(body)
        return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + bytes(body)
    except Exception:
        return data


def _gif_subblocks_end(data: bytes, start: int) -> int:
    i = start
    n = len(data)
    while i < n:
        block_len = data[i]
        i += 1
        if block_len == 0:
            return i
        i += block_len
        if i > n:
            return -1
    return -1


def strip_gif_metadata(data: bytes) -> bytes:
    """Drop GIF comments and non-animation application metadata; keep frames."""
    if len(data) < 13 or data[:6] not in {b"GIF87a", b"GIF89a"}:
        return data
    try:
        packed = data[10]
        i = 13
        if packed & 0x80:
            i += 3 * (2 ** ((packed & 0x07) + 1))
        if i > len(data):
            return data
        out = bytearray(data[:i])
        dropped = False
        n = len(data)
        while i < n:
            introducer = data[i]
            if introducer == 0x3B:
                out.append(0x3B)
                break
            if introducer == 0x2C:
                if i + 10 > n:
                    return data
                packed_img = data[i + 9]
                start = i
                i += 10
                if packed_img & 0x80:
                    i += 3 * (2 ** ((packed_img & 0x07) + 1))
                if i >= n:
                    return data
                i += 1  # LZW minimum code size
                end = _gif_subblocks_end(data, i)
                if end < 0:
                    return data
                out.extend(data[start:end])
                i = end
                continue
            if introducer == 0x21:
                if i + 2 > n:
                    return data
                label = data[i + 1]
                start = i
                end = _gif_subblocks_end(data, i + 2)
                if end < 0:
                    return data
                drop = label == 0xFE  # comment
                if label == 0xFF and i + 3 <= n:
                    app_len = data[i + 2]
                    app_id = data[i + 3:i + 3 + app_len]
                    if app_id not in _GIF_ANIM_APPS:
                        drop = True
                if drop:
                    dropped = True
                else:
                    out.extend(data[start:end])
                i = end
                continue
            return data
        return bytes(out) if dropped else data
    except Exception:
        return data


def strip_privacy_metadata(data: bytes, ext: str) -> bytes:
    if ext in {".jpg", ".jpeg"}:
        return strip_jpeg_metadata(data)
    if ext == ".png":
        return strip_png_metadata(data)
    if ext == ".webp":
        return strip_webp_metadata(data)
    if ext == ".gif":
        return strip_gif_metadata(data)
    return data


def check_hotlink() -> bool:
    """Block unauthorized third-party sites from hotlinking images."""
    referer = request.headers.get("Referer")
    if not referer:
        return True  # Allow direct browser navigation
    parsed = urlparse(referer)
    return is_allowed_host(parsed.netloc)


@app.route("/")
def index():
    if ADMIN_KEY:
        provided_key = request.args.get("key") or request.cookies.get("cdn_key")
        if provided_key != ADMIN_KEY:
            abort(403)

    files = []
    for root, _, filenames in os.walk(IMAGES_DIR):
        for name in sorted(filenames):
            if not name.startswith("."):
                full_path = os.path.join(root, name)
                rel = os.path.relpath(full_path, IMAGES_DIR).replace("\\", "/")
                size_bytes = os.path.getsize(full_path)
                ext = os.path.splitext(name)[1].lower()
                files.append({
                    "path": rel,
                    "name": name,
                    "size": format_size(size_bytes),
                    "resizable": ext in RESIZABLE_EXTS,
                })

    resp = make_response(
        render_template("index.html", files=files, site_name=SITE_NAME, github_url=GITHUB_URL)
    )
    if ADMIN_KEY and request.args.get("key") == ADMIN_KEY:
        resp.set_cookie("cdn_key", ADMIN_KEY, max_age=30 * 86400, httponly=True, samesite="Lax")
    return resp


@app.route("/images/<path:filename>")
@app.route("/<path:filename>")
def serve_image(filename):
    if not check_hotlink():
        abort(403)

    safe_path = safe_join(IMAGES_DIR, filename)
    if not safe_path or not os.path.isfile(safe_path):
        abort(404)

    ext = os.path.splitext(safe_path)[1].lower()
    w = request.args.get("w", type=int)
    h = request.args.get("h", type=int)
    q = request.args.get("q", default=82, type=int)

    # On-the-fly image resizing & WebP compression when ?w= or ?h= is passed
    if HAS_PILLOW and ext in RESIZABLE_EXTS and (w or h):
        w = min(max(w, 16), 3840) if w else None
        h = min(max(h, 16), 3840) if h else None
        q = min(max(q, 10), 100)

        with Image.open(safe_path) as img:
            img = ImageOps.exif_transpose(img)
            orig_w, orig_h = img.size

            if w and h:
                img.thumbnail((w, h), Image.Resampling.LANCZOS)
            elif w and w < orig_w:
                new_h = max(1, int(orig_h * (w / orig_w)))
                img = img.resize((w, new_h), Image.Resampling.LANCZOS)
            elif h and h < orig_h:
                new_w = max(1, int(orig_w * (h / orig_h)))
                img = img.resize((new_w, h), Image.Resampling.LANCZOS)

            buf = io.BytesIO()
            img.save(buf, format="WEBP", quality=q, method=4)
            buf.seek(0)
            response = make_response(send_file(buf, mimetype="image/webp"))
    elif ext in STRIP_META_EXTS:
        # Serve-time strip: uploads are committed to GitHub, so already-stored
        # originals are covered without rewriting the repo. Pixel data is copied
        # unchanged; only privacy metadata is removed.
        with open(safe_path, "rb") as fh:
            payload = strip_privacy_metadata(fh.read(), ext)
        mimetype = mimetypes.guess_type(safe_path)[0]
        response = make_response(payload)
        if mimetype:
            response.headers["Content-Type"] = mimetype
        response.set_etag(hashlib.sha256(payload).hexdigest())
        response.last_modified = datetime.fromtimestamp(
            os.path.getmtime(safe_path), tz=timezone.utc
        )
        response.make_conditional(request)
    else:
        response = make_response(send_from_directory(IMAGES_DIR, filename, conditional=True))

    # CORS headers
    origin = request.headers.get("Origin")
    if origin and is_allowed_host(urlparse(origin).netloc):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
    elif not origin:
        response.headers["Access-Control-Allow-Origin"] = "*"

    # Hardened security & smart caching headers
    response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"
    return response


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
